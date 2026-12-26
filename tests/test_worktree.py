"""epc worktree add, remove, merge and list, epc task start and finish, and epc sync."""

from __future__ import annotations

import base64
import builtins
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

from test_clone import SETUP
from test_clone import release_kit
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import contents
from test_epicycle import copy_tree
from test_epicycle import epc_branch
from test_epicycle import git
from test_epicycle import git_reporting
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from hoststub import ID  # noqa: E402
from hoststub import NAME  # noqa: E402
from hoststub import HostStub  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_agent import agent_cache  # noqa: E402
from test_tracking import ENV as HOST_ENV  # noqa: E402
from test_tracking import LIB  # noqa: E402
from test_tracking import REPO  # noqa: E402
from test_tracking import HostCase  # noqa: E402
from test_tracking import git as host_git  # noqa: E402
from test_tracking import overtaken  # noqa: E402

from epicycle import config  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import items  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import listing  # noqa: E402
from epicycle import lock  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import review  # noqa: E402
from epicycle import sync  # noqa: E402
from epicycle import tracking  # noqa: E402
from epicycle import workspace  # noqa: E402
from epicycle import worktree  # noqa: E402
from epicycle.git import Failure  # noqa: E402

# Runs KIT_TEST_TEARDOWN, a shell command a test sets, after logging the teardown.
TEARDOWN = 'echo "teardown $(pwd -P)" >>"$KIT_TEST_LOG"; eval "${KIT_TEST_TEARDOWN:-}"'
# Runs KIT_TEST_STOP, a shell command a test sets, then logs the setup.
STOPPED_SETUP = f'eval "${{KIT_TEST_STOP:-}}"; {SETUP}'
FIX = "; run `epc task finish app#1.1 -m <message>`, or `epc task cancel app#1.1 --reason <text>`"


# setUpModule's folder, and the remote, archives and release commits serving the fixture kit.
TMP: Path
KIT_REMOTE: Path
ARCHIVES: Path
COMMITS: dict[str, str]
# For each set of repo names built: the folder each workspace of those repos copies,
# and the files under that folder that name the folder.
TEMPLATES: dict[tuple[str, ...], tuple[Path, list[Path]]]


def setUpModule() -> None:
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS, TEMPLATES
    TEMPLATES = {}
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-worktree-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def template(names: tuple[str, ...]) -> tuple[Path, list[Path]]:
    """TEMPLATES' entry for names, built at the first call:
    a test folder holding the sources, the remotes, the workspace, the cache and the setup log.
    """
    if names not in TEMPLATES:
        builder = WorktreeTestCase()
        builder.setUp()
        builder.build(*names)
        path = os.fsencode(builder.dir)
        naming = [
            item.relative_to(builder.dir)
            for item, content in contents(builder.dir)
            if path in content
        ]
        TEMPLATES[names] = builder.dir, naming
    return TEMPLATES[names]


def unannounced(stderr: str) -> list[str]:
    """The lines of stderr but those naming a checkout command."""
    return [line for line in stderr.splitlines() if not line.startswith("epc: running checkout.")]


class WorktreeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(KIT_REMOTE),
            EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz",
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
                        "version": "v0.9.0",
                        "commit": COMMITS["v0.9.0"],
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

    def workspace(self, *names: str) -> Path:
        """A copy of the template for names.
        A test that has changed its environment builds its own workspace,
        as the build reads that environment.
        """
        if self.env != self.set_up_env:
            return self.build(*names)
        folder, naming = template(names)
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
        self, *args: object, cwd: str | Path, action: str = "add", command: str = "worktree"
    ) -> str:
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

    def commit(self, checkout: Path, name: str = "work.txt") -> None:
        (checkout / name).write_text(f"{name}\n")
        git("add", "-A", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", f"feat: add {name}", cwd=checkout)

    def feature(self, branch: str = "feat/x", *args: str) -> tuple[Path, Path]:
        ws = self.ws if self.ws.exists() else self.workspace("app")
        self.epc("worktree", "add", branch, *args, cwd=ws)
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
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        self.epc("task", "start", "plain#1.1", "feat/x", cwd=self.ws)
        checkout = self.ws / ".tasks" / "feat/x" / "plain-1.1" / "plain"
        self.commit(checkout)
        return self.ws, self.ws / "feat/x" / "plain", checkout

    def branches(self, ws: Path) -> list[str]:
        return git("branch", "--format=%(refname:short)", cwd=ws / "main" / "app").splitlines()

    def publish(self, checkout: Path, branch: str = "feat/x") -> None:
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", branch, cwd=checkout)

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
  git add -A && git -c core.hooksPath=/dev/null commit -qm "feat: move $n" && git push -q origin {branch}
""")
        script.chmod(0o755)
        return str(script)

    def checking(self, checkout: Path, check: object) -> None:
        data = json.loads((checkout / "epicycle.json").read_text())
        (checkout / "epicycle.json").write_text(json.dumps(dict(data, check=check)))
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: set the check", cwd=checkout)

    def private_terms(self, ws: Path, *terms: str) -> None:
        (ws / ".epicycle").mkdir(exist_ok=True)
        (ws / ".epicycle" / "private-terms").write_text("".join(f"{term}\n" for term in terms))

    def rewritten(self, feature: Path) -> None:
        """The user's rewrite of feature's head commit, which adds acme.txt."""
        git("rm", "-q", "acme.txt", cwd=feature)
        (feature / "ok.txt").write_text("ok\n")
        git("add", "ok.txt", cwd=feature)
        git(
            "-c",
            "core.hooksPath=/dev/null",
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


class WorktreeTemplateTest(WorktreeTestCase):
    def test_no_file_or_link_of_a_copied_workspace_names_the_templates_path(self) -> None:
        names = ("app", "lib")
        self.workspace(*names)
        path = os.fsencode(template(names)[0])
        for item, content in contents(self.dir):
            self.assertNotIn(path, content, item)


class StoppedRunTest(WorktreeTestCase):
    """A run killed ahead of a git command that writes, or of a setup command."""

    ADD = ("worktree", "add", "feat/x", "--repo", "app")
    START = ("task", "start", "app#0.1", "feat/x")
    MERGE = ("worktree", "merge", "feat/x", "--repo", "app")
    WRITES = ("worktree add", "worktree unlock", "worktree remove", "switch", "merge")

    def prepared(self, command: tuple[str, ...]) -> tuple[Path, Path]:
        """(a fresh workspace of app and lib where command can run, the folder it fills)."""
        self.setUp()
        ws = self.workspace("app", "lib")
        if command != self.ADD:
            self.epc(*self.ADD, cwd=ws)
            self.log.unlink()
        if command == self.MERGE:
            self.push_commit("app")
        task = {self.START: "app-0.1", self.MERGE: "merge"}.get(command)
        return ws, ws / ".tasks" / "feat/x" / task if task else ws / "feat/x"

    def stop(
        self,
        command: tuple[str, ...],
        ws: Path,
        step: int = 0,
        then: str = "kill -9 $PPID; exit 1",
        at: str = "",
    ) -> subprocess.CompletedProcess[str] | None:
        """Runs command, then in place of its step-th write or setup, or of a git matching at.
        at "setup <repo>" is that repo's setup.
        None where command ended before that."""
        real = shutil.which("git", path=self.env["PATH"])
        assert real is not None
        folder = Path(tempfile.mkdtemp(dir=self.dir))
        reached = folder / "reached"
        count = f"echo >>{folder}/steps; [ $(wc -l <{folder}/steps) -eq {step} ]"
        stop = f"{{ : >{reached}; {then}; }}"
        writes = "|".join(f'*" {text} "*' for text in self.WRITES)
        (folder / "git").write_text(
            f"""#!/bin/sh
real={shlex.quote(real)}
case " $* " in
  *" {at or "no such command"} "*) {stop};;
  {writes}|*" config branch."*) {count} && {stop};;
esac
exec "$real" "$@"
"""
        )
        (folder / "git").chmod(0o755)
        kept = self.env
        self.env = dict(
            kept,
            PATH=f"{folder}{os.pathsep}{kept['PATH']}",
            KIT_TEST_STOP=f'if {count} || [ "setup ${{PWD##*/}}" = "{at}" ]; then {stop}; fi',
        )
        try:
            result = self.epc(*command, cwd=ws, check=False)
        finally:
            self.env = kept
        return result if reached.exists() else None

    def rerun(self, command: tuple[str, ...], ws: Path) -> str:
        """Runs command, and where it refuses, the last command it names and command again.
        A merge that was made has nothing left to run.
        Returns the refusal."""
        result = self.epc(*command, cwd=ws, check=False)
        if result.returncode and "nothing to merge" not in result.stderr:
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            named = re.findall("`([^`]+)`", result.stderr)[-1]
            argv = shlex.split(named)
            if argv[0] == "epc":
                self.epc(*argv[1:], cwd=ws)
            else:
                run(*argv, cwd=ws, env=self.env)
            result = self.epc(*command, cwd=ws, check=False)
            if "nothing to merge" not in result.stderr:
                self.assertEqual(result.returncode, 0, result.stderr)
        return result.stderr

    def assert_done(self, command: tuple[str, ...], ws: Path, folder: Path) -> None:
        setups = self.log.read_text().splitlines()
        for repo in ("app", "lib"):
            self.assertIn(f"setup {folder / repo}", setups)
        if command == self.MERGE:
            main = self.head("origin/main", ws / "main" / "app")
            self.assertEqual(self.head("HEAD^2", ws / "feat/x" / "app"), main)
            self.assertFalse(folder.exists())
            return
        for repo in ("app", "lib"):
            self.assertEqual(git("status", "--porcelain", cwd=folder / repo), "")
        self.assertFalse((self.admin_of(folder / "app") / "locked").exists())
        self.assertEqual(
            (self.admin_of(folder / "lib") / "locked").read_text().strip(), layout.PEER_LOCK
        )
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", ws / "main/app"), "main")

    def test_epc_worktree_add_run_again_after_a_stop_at_any_step_finishes(self) -> None:
        for step in range(1, 30):
            with self.subTest(step=step):
                ws, folder = self.prepared(self.ADD)
                if self.stop(self.ADD, ws, step) is None:
                    break
                self.rerun(self.ADD, ws)
                self.assert_done(self.ADD, ws, folder)
        self.assertGreater(step, 6)

    def test_epc_task_start_run_again_after_a_stop_ahead_of_the_peer_finishes(self) -> None:
        ws, folder = self.prepared(self.START)
        self.assertIsNotNone(self.stop(self.START, ws, at="--detach"))
        self.rerun(self.START, ws)
        self.assert_done(self.START, ws, folder)

    def test_epc_worktree_merge_run_again_after_a_stop_finishes_or_names_the_abort(self) -> None:
        for at in (
            "worktree add -q --lock",
            "setup lib",
            "merge -q --no-ff",
            "worktree unlock",
            "merge -q --ff-only",
            "worktree remove",
        ):
            with self.subTest(at):
                ws, folder = self.prepared(self.MERGE)
                self.assertIsNotNone(self.stop(self.MERGE, ws, at=at))
                self.rerun(self.MERGE, ws)
                self.assert_done(self.MERGE, ws, folder)

    def test_a_second_merge_ahead_of_the_merge_commit_of_the_first_is_refused(self) -> None:
        ws, folder = self.prepared(self.MERGE)
        # Without a check.feature, no check turn holds the second run back.
        self.checking(ws / "feat/x" / "app", {"commit": "true"})
        said = self.dir / "said"
        again = shlex.join(
            ["env", f"PATH={self.env['PATH']}", sys.executable, "-B", str(EPC), *self.MERGE]
        )
        then = f'(cd {ws} && {again}) 2>{said}; echo $? $PPID >>{said}; exec "$real" "$@"'
        first = self.stop(self.MERGE, ws, then=then, at="merge -q --no-ff")
        assert first is not None
        self.assertEqual(first.returncode, 0, first.stderr)
        refusal, status = said.read_text().splitlines()
        self.assertEqual(status.split()[0], "1")
        self.assertIn(f"process {status.split()[1]} ", refusal)
        self.assert_done(self.MERGE, ws, folder)

    def test_a_worktree_git_left_half_made_is_refused_with_the_command_removing_it(self) -> None:
        half = '"$real" "$@" --no-checkout; kill -9 $PPID; exit 1'
        for repo, at in (("app", "worktree add -q --lock"), ("lib", "--detach")):
            with self.subTest(repo):
                ws, folder = self.prepared(self.ADD)
                self.assertIsNotNone(self.stop(self.ADD, ws, then=half, at=at))
                mine = folder / repo / "mine.txt"
                mine.write_text("mine\n")
                self.assertIn(str(folder / repo), self.refused(*self.ADD[2:], cwd=ws))
                self.assertTrue(mine.exists())
                self.rerun(self.ADD, ws)
                self.assert_done(self.ADD, ws, folder)

    def test_work_put_in_an_unfinished_worktree_stays(self) -> None:
        for command, repo in ((self.ADD, "app"), (self.ADD, "lib"), (self.MERGE, "app")):
            with self.subTest(command=command[1], repo=repo):
                ws, folder = self.prepared(command)
                self.assertIsNotNone(self.stop(command, ws, at=f"setup {repo}"))
                target = folder / repo
                self.commit(target, "committed.txt")
                (target / "README.md").write_text("changed\n")
                (target / "untracked.txt").write_text("mine\n")
                held = self.head("HEAD", target)
                result = self.epc(*command, cwd=ws, check=False)
                self.assertEqual(result.returncode, int(command == self.MERGE), result.stderr)
                if command == self.ADD:
                    self.assertIn(f"setup {target}", self.log.read_text().splitlines())
                self.assertEqual(self.head("HEAD", target), held)
                self.assertEqual((target / "README.md").read_text(), "changed\n")
                self.assertTrue((target / "untracked.txt").exists())

    def test_epc_sync_adds_no_peer_to_a_folder_whose_first_worktree_is_still_in_its_setup(
        self,
    ) -> None:
        ws, folder = self.prepared(self.ADD)
        said = self.dir / "said"
        sync = shlex.join(
            ["env", "-u", "KIT_TEST_STOP", f"PATH={self.env['PATH']}"]
            + [sys.executable, "-B", str(EPC), "sync"]
        )
        then = (
            f"(cd {ws} && {sync}) >{said} 2>&1; echo $? >>{said}; "
            f"[ ! -e {folder}/lib ] || echo filled >>{said}"
        )
        added = self.stop(self.ADD, ws, then=then, at="setup app")
        assert added is not None
        self.assertEqual(added.returncode, 0, added.stderr)
        *lines, status = said.read_text().splitlines()
        self.assertEqual(status, "0", lines)
        self.assertRegex(lines[-1], rf"{folder} as it is: process \d+ is adding {folder}/app$")
        self.assert_done(self.ADD, ws, folder)

    def test_a_drop_after_a_stop_leaves_no_branch_or_worktree(self) -> None:
        cancel = ("task", "cancel", "app#0.1", "feat/x", "--reason", "dropped")
        abort = ("worktree", "merge", "--abort", "feat/x")
        for command, at, drop in (
            (self.START, "setup lib", cancel),
            (self.MERGE, "setup lib", abort),
            (self.MERGE, "worktree unlock {}/lib", abort),
            (self.MERGE, "worktree remove {}/lib", abort),
        ):
            with self.subTest(command=command[1], at=at):
                ws, folder = self.prepared(command)
                self.assertIsNotNone(self.stop(command, ws, at=at.format(folder)))
                self.epc(*drop, cwd=ws)
                self.assertFalse(folder.exists())
                self.assertEqual(git("branch", "--list", "task/*", cwd=ws / "main" / "app"), "")

    def test_a_rerun_holds_the_peers_the_stopped_run_recorded(self) -> None:
        ws, folder = self.prepared(self.ADD)
        self.assertIsNotNone(self.stop((*self.ADD, "--peers", "lib"), ws, at="--detach"))
        self.assertIn("lib", self.refused("feat/x", "--repo", "app", "--peers", "none", cwd=ws))
        self.epc(*self.ADD, "--peers", "lib", cwd=ws)
        self.assert_done(self.ADD, ws, folder)

    def test_an_interrupt_waits_for_git_exits_130_without_a_traceback_and_a_rerun_finishes(
        self,
    ) -> None:
        # The first sleep lets epc reach its wait for git.
        then = 'sleep 1; kill -INT $PPID; sleep 1; exec "$real" "$@"'
        ws, folder = self.prepared(self.ADD)
        result = self.stop(self.ADD, ws, then=then, at="worktree add -q --lock")
        assert result is not None
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(git("status", "--porcelain", cwd=folder / "app"), "")
        self.rerun(self.ADD, ws)
        self.assert_done(self.ADD, ws, folder)

    FINISH = ("task", "finish", "app#1.1", "feat/x", "-m", "feat: work")

    def kill_at(self, at: str, ws: Path, command: tuple[str, ...], first: str = "") -> None:
        """Kills command at the git matching at, once first, a shell command, ran."""
        # The processes of epc from git's parent up: one left would put the worktree back.
        # Reads /proc where it exists, else ps.
        kill = r"""; p=$$; all=
while [ "$p" -gt 1 ]; do
  if [ -e /proc/self/stat ]; then
    p=$(sed 's/.*) [^ ]* \([0-9]*\).*/\1/' "/proc/$p/stat"); ran=$(tr '\0' ' ' <"/proc/$p/cmdline")
  else
    p=$(ps -o ppid= -p "$p" | tr -d ' '); ran=$(ps -o command= -p "$p")
  fi
  all="$p $all"
  case "$ran" in *"bin/epc "*) kill -9 $all; break;; esac
done; exit 1"""
        stopped = self.stop(command, ws, then=(first or ":") + kill, at=at)
        assert stopped is not None
        self.assertEqual(stopped.returncode, -signal.SIGKILL, stopped.stderr)

    def finish_killed(self, at: str, ws: Path, checkout: Path, first: str = "") -> None:
        """Kills the finish of app#1.1 as kill_at does, then runs it again."""
        self.kill_at(at, ws, self.FINISH, first)
        self.epc(*self.FINISH, cwd=ws)
        primary = ws / "main" / "app"
        log = git("log", "--format=%B", "feat/x", cwd=primary)
        self.assertEqual(log.count("Task: #1.1"), 1, log)
        self.assertEqual(self.head("origin/feat/x", primary), self.head("feat/x", primary))
        self.assertFalse(checkout.parent.exists())
        self.assertEqual(git("branch", "--list", "task/*", cwd=primary), "")

    def test_epc_task_finish_run_again_after_a_kill_at_any_step_finishes(self) -> None:
        for at in (
            "reset -q --soft",
            "push",
            "merge -q --ff-only",
            "worktree remove",
            "update-ref -d",
        ):
            with self.subTest(at):
                self.setUp()
                ws, _, checkout = self.task()
                self.finish_killed(at, ws, checkout)
        with self.subTest("once its branch is deleted"):
            self.setUp()
            ws, _, checkout = self.task()
            self.finish_killed("update-ref -d", ws, checkout, first='"$real" "$@"')

    def test_a_killed_finish_finishes_where_feature_and_task_changed_one_file(self) -> None:
        ws, feature, checkout = self.task()
        for at, text in ((feature, "# app\n\nfeature\n"), (checkout, "task\n\n# app\n")):
            (at / "README.md").write_text(text)
            git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: edit", cwd=at)
        self.finish_killed("commit -q -m", ws, checkout)
        self.assertEqual((feature / "README.md").read_text(), "task\n\n# app\n\nfeature\n")

    def test_a_whitespace_change_staged_after_a_kill_stays_through_the_finish_run_again(
        self,
    ) -> None:
        ws, _, checkout = self.task()
        code = checkout / "code.py"
        code.write_text("if a:\n    b()\nc()\n")
        self.commit(checkout, "more.txt")
        self.kill_at("commit -q -m", ws, self.FINISH)
        code.write_text("if a:\n    b()\n    c()\n")
        git("add", "code.py", cwd=checkout)
        said = self.refused(*self.FINISH[2:], cwd=ws, command="task", action="finish")
        self.assertIn("code.py", said)
        self.assertEqual(code.read_text(), "if a:\n    b()\n    c()\n")

    def test_epc_worktree_remove_run_again_after_a_kill_ahead_of_the_branch_deletes_it(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        remove = ("worktree", "remove", "app#1.1")
        self.kill_at("update-ref -d", ws, remove)
        self.assertEqual(self.branches(ws), ["feat/x", "main", "task/feat/x/app-1.1"])
        self.epc(*remove, cwd=ws)
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertFalse((ws / ".tasks").exists())

    def test_work_put_on_the_branch_a_killed_finish_left_alone_stays_until_another_holds_it(
        self,
    ) -> None:
        ws, _, _ = self.task()
        primary, branch = ws / "main" / "app", "task/feat/x/app-1.1"
        self.kill_at("update-ref -d", ws, self.FINISH)
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        other = ws / ".tasks" / "feat/x" / "app-1.2" / "app"
        run("git", "worktree", "add", "-q", self.dir / "late", branch, cwd=primary, env=self.env)
        self.commit(self.dir / "late", "late.txt")
        late = self.head("HEAD", self.dir / "late")
        git("worktree", "remove", self.dir / "late", cwd=primary)
        said = self.refused(*self.FINISH[2:], cwd=ws, command="task", action="finish")
        self.assertIn(f"`git merge {late[:12]}`", said)
        self.assertEqual(self.head(branch, primary), late)
        git("-c", "core.hooksPath=/dev/null", "merge", "-q", late[:12], cwd=other)
        self.epc(*self.FINISH, cwd=ws)
        self.assertNotIn(branch, self.branches(ws))
        self.assertTrue((other / "late.txt").exists())

    def test_a_finish_killed_once_the_worktrees_git_file_is_gone_names_the_folder_to_delete(
        self,
    ) -> None:
        ws, _, checkout = self.task()
        dotgit = shlex.quote(str(checkout / ".git"))
        self.kill_at("worktree remove", ws, self.FINISH, first=f"rm {dotgit}")
        for command in (self.FINISH, ("worktree", "remove", "app#1.1")):
            with self.subTest(command=command[1]):
                said = self.refused(*command[2:], cwd=ws, command=command[0], action=command[1])
                self.assertIn(f"{checkout} holds no .git", said)
        shutil.rmtree(checkout)
        self.epc(*self.FINISH, cwd=ws)
        self.assertFalse(checkout.parent.exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    @unittest.skipIf(os.geteuid() == 0, "root deletes from a folder without write permission")
    def test_a_task_folder_git_cannot_delete_is_named_until_it_is_gone_then_its_branch_goes(
        self,
    ) -> None:
        ws, _, checkout = self.task()
        finish = ("app#1.1", "feat/x", "-m", "feat: work")
        dotgit, kept = (checkout / ".git").read_text(), checkout / "build.log"
        kept.mkdir()
        (kept / "out.txt").write_text("out\n")
        kept.chmod(0o555)
        try:
            for _ in range(2):
                said = self.refused(*finish, cwd=ws, command="task", action="finish")
                self.assertIn(str(checkout), said)
                # git deletes the entries in no set order: .git may be left.
                (checkout / ".git").write_text(dotgit)
        finally:
            kept.chmod(0o755)
        shutil.rmtree(checkout)
        self.epc("task", "finish", *finish, cwd=ws)
        self.assertFalse(checkout.parent.exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])


class UnfinishedTest(unittest.TestCase):
    def test_unfinished_takes_a_stopped_runs_worktree_and_refuses_a_live_or_half_made_one(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        target, admin = folder / "app", folder / "admin"
        target.mkdir()
        admin.mkdir()
        (target / ".git").write_text(f"gitdir: {admin}\n")
        ended = subprocess.Popen(["true"])
        ended.wait()
        live, dead = (f"{layout.UNFINISHED} {pid}" for pid in (os.getppid(), ended.pid))
        for reason, index, said in (
            (dead, True, None),
            (live, True, f"process {os.getppid()} "),
            (live, False, f"process {os.getppid()} "),
            (dead, False, f"worktree remove -f -f {target}"),
        ):
            with self.subTest(reason=reason, index=index):
                (admin / "locked").write_text(reason)
                (admin / "index").unlink(missing_ok=True)
                if index:
                    (admin / "index").touch()
                if said is None:
                    self.assertTrue(worktree.unfinished(folder, target))
                    continue
                with self.assertRaises(Failure) as caught:
                    worktree.unfinished(folder, target)
                self.assertIn(said, str(caught.exception))
        (admin / "locked").write_text(layout.PEER_LOCK)
        self.assertFalse(worktree.unfinished(folder, target))


class FinishingTest(unittest.TestCase):
    def test_a_file_system_without_locks_is_named_by_the_folder_on_it(self) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        refused = lock.Refusal("cannot lock")
        with (
            mock.patch.object(worktree.layout, "path", return_value=folder),
            mock.patch.object(worktree, "live_record", return_value=folder),
            mock.patch.object(lock, "try_lock", side_effect=refused),
            self.assertRaises(Failure) as caught,
            worktree.finishing(layout.Workspace(folder, {}), "app", "feat/x", "app#1.1", "rerun"),
        ):
            pass
        self.assertIn(str(folder), str(caught.exception))
        self.assertNotIn("EPICYCLE_CACHE", str(caught.exception))


class WorktreeAddTest(WorktreeTestCase):
    def test_epc_worktree_add_with_a_git_below_the_floor_on_path_refuses_and_changes_nothing(
        self,
    ) -> None:
        ws = self.workspace("app")
        before = snapshot(ws)
        self.env = git_reporting(self.dir / "old-git", self.env)
        self.assertEqual(
            self.refused("feat/x", cwd=ws),
            "epc worktree add: needs git 2.54 or later; found git 2.53.0\n",
        )
        self.assertEqual(snapshot(ws), before)

    def test_epc_worktree_add_puts_a_feature_worktree_under_the_branch_folder_on_a_branch_created_from_origins_default_branch(
        self,
    ) -> None:
        ws = self.workspace("app")
        tip = self.push_commit("app")
        out = self.epc("worktree", "add", "feat/x", cwd=ws).stdout
        feature = ws / "feat/x" / "app"
        self.assertIn(f"epc: added {feature} on the new branch feat/x from main", out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(self.branch_config("branch.feat/x.remote", feature), "")

    def test_epc_worktree_add_shares_a_root_folder_with_the_users_files(self) -> None:
        ws = self.workspace("app")
        (ws / "Docs").mkdir()
        (ws / "Docs" / "notes.txt").write_text("mine\n")
        self.epc("worktree", "add", "docs/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "docs" / "x" / "app"), "docs/x")
        self.assertEqual((ws / "Docs" / "notes.txt").read_text(), "mine\n")

    def test_epc_worktree_add_starts_a_new_feature_branch_at_upstreams_default_branch_in_a_repo_listing_upstream(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        run("git", "clone", "-q", "--bare", self.dir / "app.git", self.dir / "up.git", cwd=self.dir)
        tip = self.push_commit("up")
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = str(self.dir / "up.git")
        (ws / "epicycle.json").write_text(json.dumps(data))
        git("remote", "add", "upstream", str(self.dir / "up.git"), cwd=primary)
        out = self.epc("worktree", "add", "feat/x", cwd=ws).stdout
        feature = ws / "feat/x" / "app"
        self.assertIn(f"epc: added {feature} on the new branch feat/x from upstream/main", out)
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertNotEqual(self.head("origin/main", primary), tip)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", feature), "main")
        self.assertEqual(self.branch_config("branch.feat/x.epicycleStart", feature), tip)

    def test_epc_worktree_add_after_upstream_renames_its_default_branch_names_git_remote_set_head_upstream_auto(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        upstream = self.dir / "up.git"
        run("git", "clone", "-q", "--bare", self.dir / "app.git", upstream, cwd=self.dir)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = str(upstream)
        (ws / "epicycle.json").write_text(json.dumps(data))
        git("remote", "add", "upstream", str(upstream), cwd=primary)
        git("fetch", "-q", "upstream", cwd=primary)
        git("remote", "set-head", "upstream", "main", cwd=primary)
        git("branch", "-m", "main", "trunk", cwd=upstream)
        git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=upstream)
        result = self.epc("worktree", "add", "feat/x", cwd=ws, check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(
            f"the upstream of app holds no branch main, the default branch its HEAD names; run "
            f"`git -C {primary} remote set-head upstream --auto`",
            result.stderr,
        )
        git("remote", "set-head", "upstream", "--auto", cwd=primary)
        out = self.epc("worktree", "add", "feat/x", cwd=ws).stdout
        self.assertIn(
            f"epc: added {ws / 'feat/x' / 'app'} on the new branch feat/x from upstream/trunk", out
        )

    def test_epc_worktree_add_take_takes_a_branch_patch_1_that_origin_holds(self) -> None:
        ws = self.workspace("app")
        tip = self.push_commit("app", "patch-1")
        out = self.epc("worktree", "add", "patch-1", "--take", cwd=ws).stdout
        feature = ws / "patch-1" / "app"
        self.assertIn(f"epc: added {feature} on patch-1 from origin/patch-1", out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "patch-1")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(self.branch_config("branch.patch-1.remote", feature), "origin")
        self.assertEqual(self.branch_config("branch.patch-1.merge", feature), "refs/heads/patch-1")

    def test_epc_worktree_add_of_a_branch_on_origin_names_taking_it_over_at_the_users_word(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.push_commit("app", "feat/x")
        for args in ((), ("--base", "main")):
            with self.subTest(args=args):
                stderr = self.refused("feat/x", *args, cwd=ws)
                self.assertEqual(
                    stderr,
                    "epc worktree add: feat/x exists on origin; name another branch, or at the "
                    "user's word run `epc worktree add feat/x --take`\n",
                )
                self.assertFalse((ws / "feat/x").exists())
                self.assertEqual(git("branch", "--list", "feat/x", cwd=ws / "main" / "app"), "")

    def test_epc_worktree_add_refuses_a_new_branch_fix_x_a_new_branch_epic_x_and_a_new_branch_feat_adding_no_worktree(
        self,
    ) -> None:
        ws = self.workspace("app")
        types = "feat, fix, perf, refactor, test, docs, build, ci, chore, style, revert"
        before = sorted(ws.iterdir())
        for branch in ("fix-x", "epic/x", "feat/"):
            with self.subTest(branch=branch):
                stderr = self.refused(branch, cwd=ws)
                self.assertEqual(
                    stderr,
                    "epc worktree add: 'feat/' is no valid branch name\n"
                    if branch == "feat/"
                    else f"epc worktree add: {branch} is no feature name; name it "
                    f"<type>/<slug>, the type one of {types}\n",
                )
                self.assertEqual(sorted(ws.iterdir()), before)
                self.assertEqual(self.branches(ws), ["main"])
                self.assertEqual(
                    len(git("worktree", "list", cwd=ws / "main" / "app").splitlines()), 1
                )

    def test_epc_worktree_add_resumes_a_feature_it_started_on_its_branch(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        tip = self.head("HEAD", feature)
        git("worktree", "remove", feature, cwd=ws / "main" / "app")
        self.push_commit("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)

    def test_epc_worktree_add_refuses_a_local_branch_it_did_not_start_with_the_commits_only_it_holds(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("switch", "-q", "-c", "feat/x", cwd=primary)
        self.commit(primary)
        git("switch", "-q", "main", cwd=primary)
        stderr = self.refused("feat/x", cwd=ws)
        self.assertIn(" 1 of its commits ", stderr)
        self.assertFalse((ws / "feat/x").exists())
        delete, rerun = re.findall(r"`([^`]*)`", stderr)
        self.assertEqual(rerun, "epc worktree add feat/x")
        run(*shlex.split(delete), cwd=ws)
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "feat/x")

    def test_epc_worktree_add_names_taking_over_a_local_branch_whose_commits_origin_holds(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        tip = self.push_commit("app", "feat/x")
        git("fetch", "-q", "origin", cwd=primary)
        git("branch", "-q", "--no-track", "feat/x", "origin/feat/x", cwd=primary)
        stderr = self.refused("feat/x", cwd=ws)
        self.assertNotIn("branch -D", stderr)
        (command,) = re.findall(r"`([^`]*)`", stderr)
        self.assertEqual(command, "epc worktree add feat/x --take")
        self.epc(*shlex.split(command)[1:], cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)

    def test_epc_worktree_add_names_no_take_or_removal_of_a_default_branch_named_develop(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary, bare = ws / "main" / "app", self.dir / "app.git"
        git("branch", "develop", "main", cwd=bare)
        git("symbolic-ref", "HEAD", "refs/heads/develop", cwd=bare)
        git("fetch", "-q", "origin", cwd=primary)
        git("remote", "set-head", "origin", "develop", cwd=primary)
        for local in (False, True):
            with self.subTest(local=local):
                if local:
                    git("branch", "-q", "--no-track", "develop", "main", cwd=primary)
                self.assertEqual(
                    self.refused("develop", cwd=ws),
                    "epc worktree add: develop is the default branch of app; name another branch\n",
                )

    def github(self) -> HostStub:
        """Serves app's origin as GitHub's example/app, git still fetching its local remote."""
        ws = self.workspace("app")
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        host.permission("example/app", "alice", "write")
        host.stored = "token"
        folder = Path(tempfile.mkdtemp(dir=self.dir))
        host.cli(folder)
        path = f"{folder}{os.pathsep}{self.env['PATH']}"
        self.env = dict(self.env, **host.env(), PATH=path)
        return host

    def test_epc_worktree_add_of_a_branch_on_github_names_the_ways_on_of_its_pr(self) -> None:
        host = self.github()
        clone = self.scratch()
        tips = {}
        for name in ("open", "issue", "merged", "later", "closed", "reclosed", "none"):
            git("switch", "-q", "-c", f"feat/{name}", "origin/main", cwd=clone)
            (clone / f"{name}.txt").write_text("work\n")
            git("add", "-A", cwd=clone)
            git("commit", "-qm", "feat: work", cwd=clone)
            git("push", "-q", "origin", f"feat/{name}", cwd=clone)
            tips[name] = self.head("HEAD", clone)
        host.pull("example/app", 1, "alice", head="feat/open", sha=tips["open"])
        host.issue("example/app", 2, "alice", title="`feat/issue`: a feature", body="")
        host.pull("example/app", 3, "alice", head="feat/merged", merged=True, sha=tips["merged"])
        host.pull("example/app", 4, "alice", head="feat/later", merged=True, sha="a" * 40)
        host.pull("example/app", 5, "alice", head="feat/closed", state="closed")
        host.pull(
            "example/app", 6, "alice", head="feat/reclosed", merged=True, sha=tips["reclosed"]
        )
        host.pull("example/app", 7, "alice", head="feat/reclosed", state="closed")
        # name: (the reference named, takes it over, removes it, names the last commit)
        rows = {
            "open": ("example/app#1", True, False, False),
            "issue": ("example/app#2", True, False, False),
            "merged": ("example/app#3", False, True, False),
            "later": (None, True, True, True),
            "closed": ("example/app#5", True, True, False),
            "reclosed": ("example/app#6", False, True, False),
            "none": (None, True, True, True),
        }
        for name, (reference, takes, removes, commit) in rows.items():
            with self.subTest(name):
                stderr = self.refused(f"feat/{name}", cwd=self.ws)
                self.assertEqual(stderr.count("\n"), 1, stderr)
                self.assertEqual(f"`epc worktree add feat/{name} --take`" in stderr, takes, stderr)
                page = f"https://github.com/example/app/branches/all?query=feat%2F{name}"
                self.assertEqual(page in stderr, removes, stderr)
                if reference:
                    self.assertIn(reference, stderr)
                else:
                    self.assertNotIn("example/app#", stderr)
                last = git("log", "-1", "--format=%h %as", f"feat/{name}", cwd=clone)
                short, date = last.split()
                self.assertEqual(short in stderr and date in stderr, commit, stderr)
                self.assertFalse((self.ws / "feat" / name).exists())

    def test_epc_worktree_add_reads_the_prs_upstream_has_of_a_branch(self) -> None:
        host = self.github()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = "https://github.com/up/app.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host.repo("up/app")
        tip = self.push_commit("app", "feat/x")
        host.pull("up/app", 9, "alice", head="feat/x", head_repo="example/app", sha=tip)
        stderr = self.refused("feat/x", cwd=self.ws)
        self.assertIn("up/app#9", stderr)
        self.assertNotIn("https://", stderr)

    def test_epc_worktree_add_reads_the_feature_issue_once_for_its_refusal(self) -> None:
        host = self.github()
        self.push_commit("app", "feat/x")
        self.refused("feat/x", cwd=self.ws)
        listed = [path for path in host.server.requests if "/issues?state=open" in path]
        self.assertEqual(len(listed), 1, host.server.requests)

    def test_epc_worktree_add_with_a_host_that_does_not_answer_refuses_without_the_prs_state(
        self,
    ) -> None:
        self.github()
        self.push_commit("app", "feat/x")
        self.env["EPICYCLE_GITHUB_API"] = "http://127.0.0.1:9"
        stderr = self.refused("feat/x", cwd=self.ws)
        self.assertIn("`epc worktree add feat/x --take`", stderr)
        self.assertNotIn("https://", stderr)
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_task_start_refuses_an_id_outside_the_form_and_an_id_naming_a_repo_outside_the_workspace_in_one_line(
        self,
    ) -> None:
        ws, _ = self.feature()
        for task in ("1", "app-1.1", "app#1", "owner/#1.1"):
            with self.subTest(task=task):
                self.assertEqual(
                    self.refused(task, "feat/x", cwd=ws, command="task", action="start"),
                    f"epc task start: {task} names no task; write <repo>#<n>.<k>\n",
                )
        self.assertEqual(
            self.refused("web#1.1", "feat/x", cwd=ws, command="task", action="start"),
            "epc task start: the workspace holds no repo web; it holds app\n",
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_start_on_a_local_branch_add_did_not_start_names_commands_that_work(
        self,
    ) -> None:
        ws = self.workspace("app")
        for name in ("behind", "ahead", "diverged"):
            git("branch", f"feat/{name}", "main", cwd=self.dir / "app.git")
        self.push_commit("app", "feat/behind")
        primary = ws / "main" / "app"
        git("fetch", "-q", "origin", cwd=primary)
        made = git("commit-tree", "main^{tree}", "-p", "main", "-m", "feat: local", cwd=primary)
        ahead = git(
            "commit-tree", "main^{tree}", "-p", "origin/feat/ahead", "-m", "feat: on", cwd=primary
        )
        # name: the local branch's commit: behind origin's, ahead of it, diverged, without one
        rows = {"behind": "main", "ahead": ahead, "diverged": made, "local": made}
        for number, (name, at) in enumerate(rows.items(), 1):
            with self.subTest(name):
                branch = f"feat/{name}"
                git("branch", "-q", "--no-track", branch, at, cwd=primary)
                stderr = self.refused(
                    f"app#{number}.1", branch, cwd=ws, command="task", action="start"
                )
                for command in re.findall(r"`([^`]*)`", stderr):
                    program, *args = shlex.split(command)
                    if program == "git":
                        git(*args, cwd=ws)
                    else:
                        self.epc(*args, cwd=ws)
                self.assertEqual(git("branch", "--show-current", cwd=ws / branch / "app"), branch)
                if at != "main":
                    self.assertEqual(self.head("HEAD", ws / branch / "app"), at)

    def test_epc_task_start_creates_the_task_branch_from_the_feature_head_under_tasks(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        feature = ws / "feat/x" / "app"
        (feature / "work.txt").write_text("work\n")
        git("add", "-A", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: work", cwd=feature)
        out = self.epc("task", "start", "app#5.1", "feat/x", cwd=feature).stdout
        task = ws / ".tasks" / "feat/x" / "app-5.1" / "app"
        self.assertIn(f"epc: added {task} on the new branch task/feat/x/app-5.1", out)
        self.assertEqual(git("branch", "--show-current", cwd=task), "task/feat/x/app-5.1")
        self.assertEqual(self.head("HEAD", task), self.head("HEAD", feature))

    def test_epc_task_start_names_the_move_of_a_feature_worktree_in_another_folder(
        self,
    ) -> None:
        ws, feature = self.feature()
        elsewhere = ws / "odd" / "app"
        elsewhere.parent.mkdir()
        git("worktree", "move", feature, elsewhere, cwd=ws / "main" / "app")
        refused = self.epc("task", "start", "app#1.1", "feat/x", cwd=ws, check=False)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(str(elsewhere), refused.stderr)
        self.assertIn("`epc convert --worktrees`", refused.stderr)
        self.assertFalse((ws / ".tasks").exists())
        self.epc("convert", "--worktrees", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertTrue((ws / ".tasks" / "feat/x" / "app-1.1" / "app").is_dir())

    def test_epc_worktree_add_and_remove_name_the_move_of_a_feature_worktree_that_convert_then_makes(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        feature, elsewhere = ws / "feat/x" / "app", ws / "odd" / "app"
        elsewhere.parent.mkdir()
        git("worktree", "move", feature, elsewhere, cwd=ws / "main" / "app")
        self.epc("worktree", "add", "feat/x", "--repo", "lib", cwd=ws)
        self.assertFalse(feature.exists())
        for action, args in (("add", ("--repo", "app")), ("remove", ())):
            with self.subTest(action=action):
                stderr = self.refused("feat/x", *args, cwd=ws, action=action)
                self.assertIn(str(elsewhere), stderr)
                self.assertIn("`epc convert --worktrees`", stderr)
        self.assertTrue((ws / "feat/x" / "lib").is_dir())
        self.epc("convert", "--worktrees", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_task_start_names_the_switch_of_a_task_worktree_holding_the_feature(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.2" / "app"
        git("worktree", "remove", feature, cwd=ws / "main" / "app")
        git("switch", "-q", "feat/x", cwd=checkout)
        refused = self.epc("task", "start", "app#1.1", "feat/x", cwd=ws, check=False)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(f"git -C {checkout} switch task/feat/x/app-1.2`", refused.stderr)

    def test_epc_task_start_names_the_repair_or_removal_of_a_deleted_folder_elsewhere(
        self,
    ) -> None:
        ws, feature = self.feature()
        elsewhere = ws / "odd" / "app"
        elsewhere.parent.mkdir()
        git("worktree", "move", feature, elsewhere, cwd=ws / "main" / "app")
        shutil.rmtree(elsewhere)
        refused = self.epc("task", "start", "app#1.1", "feat/x", cwd=ws, check=False)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("worktree repair", refused.stderr)
        self.assertIn(f"worktree remove {elsewhere}`", refused.stderr)

    def test_epc_worktree_add_writes_the_features_base_and_start_commit_to_its_branch_config(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        tip = self.push_commit("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleStart", primary), tip)
        self.commit(ws / "feat/x" / "app")
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        self.epc("worktree", "add", "feat/z", "--base", "origin/main", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "main")
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", primary), "feat/x")
        self.assertEqual(
            self.branch_config("branch.feat/y.epicycleStart", primary), self.head("feat/x", primary)
        )
        self.assertEqual(self.branch_config("branch.feat/z.epicycleBase", primary), "main")
        self.assertFalse((primary / ".git" / "config.worktree").exists())
        self.assertEqual(self.branch_config("extensions.worktreeConfig", primary), "")

    def test_epc_worktree_add_runs_setup_in_the_new_worktree_from_the_repos_own_config_or_the_workspaces_entry(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(check="true", checkout={"setup": SETUP})
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.log.unlink()
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--repo", "plain", cwd=ws)
        self.assertEqual(
            self.log.read_text().splitlines(),
            [f"setup {ws / 'feat/x' / 'app'}", f"setup {ws / 'feat/x' / 'plain'}"],
        )

    def test_epc_task_start_adds_its_worktree_beside_one_git_named_alike(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x-app-1.1", cwd=ws)
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        task = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=task), "task/feat/x/app-1.1")
        other = ws / "feat/x-app-1.1" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=other), "feat/x-app-1.1")

    def test_epc_worktree_add_takes_a_name_freed_by_a_renamed_branch_and_moved_folder(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("worktree", "add", "feat/x", cwd=ws)
        git("branch", "-m", "feat/x", "feat/y", cwd=primary)
        (ws / "feat/y").mkdir()
        git("worktree", "move", ws / "feat/x" / "app", ws / "feat/y" / "app", cwd=primary)
        self.epc("worktree", "add", "feat/x", cwd=ws)
        for branch in ("feat/x", "feat/y"):
            self.assertEqual(git("branch", "--show-current", cwd=ws / branch / "app"), branch)

    def test_a_core_hookspath_the_setup_sets_is_unset_whether_the_setup_passes_or_fails(
        self,
    ) -> None:
        setup = (
            'git config core.hooksPath .husky/_ && test "$(basename "$(dirname "$PWD")")" = main'
        )
        cloned = self.epc("clone", self.remote("app", setup=setup), "--dir", "ws", cwd=self.outside)
        main = self.ws / "main" / "app"
        self.assertIn(".husky/_", cloned.stdout)
        self.assertEqual(self.branch_config("core.hooksPath", main), "")
        self.refused("feat/x", cwd=self.ws)
        self.assertEqual(self.branch_config("core.hooksPath", main), "")

    def test_a_failing_setup_keeps_its_own_error_where_core_hookspath_cannot_be_unset(
        self,
    ) -> None:
        setup = (
            'test "$(basename "$(dirname "$PWD")")" = main || { git config core.hooksPath .husky/_; '
            ': >"$(git rev-parse --git-common-dir)/config.lock"; exit 3; }'
        )
        self.epc("clone", self.remote("app", setup=setup), "--dir", "ws", cwd=self.outside)
        error = self.refused("feat/x", cwd=self.ws)
        self.assertIn("checkout.setup exited 3", error)
        self.assertIn("--unset-all core.hooksPath", error)

    def test_a_setup_in_a_repo_without_epicycle_json_keeps_the_core_hookspath_it_sets(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(checkout={"setup": "git config core.hooksPath .husky/_"})
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("worktree", "add", "feat/x", "--repo", "plain", cwd=ws)
        self.assertEqual(self.branch_config("core.hooksPath", ws / "main" / "plain"), ".husky/_")

    def test_a_branch_without_epicycle_json_leaves_the_repos_shims_on(self) -> None:
        ws = self.workspace("app")
        clone = self.scratch()
        git("switch", "-qc", "feat/old", cwd=clone)
        git("rm", "-q", "epicycle.json", cwd=clone)
        git("commit", "-qm", "chore: drop the file", cwd=clone)
        git("push", "-q", "origin", "feat/old", cwd=clone)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"].update(checkout={"setup": "git config core.hooksPath .husky/_"})
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("worktree", "add", "feat/old", "--take", cwd=ws)
        self.assertEqual(self.branch_config("core.hooksPath", ws / "main" / "app"), "")

    def test_a_worktree_holding_epicycle_json_turns_the_shims_on_before_its_setup_until_none_does(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        shim = ws / "main" / "plain" / ".git" / "hooks" / "commit-msg"
        self.assertFalse(shim.exists())
        clone = self.scratch("plain")
        git("switch", "-qc", "chore/epicycle", cwd=clone)
        pinned = json.loads((ws / "main" / "app" / "epicycle.json").read_text())
        pinned["checkout"] = {"setup": f"test -f {shlex.quote(str(shim))}"}
        (clone / "epicycle.json").write_text(json.dumps(pinned))
        git("add", "epicycle.json", cwd=clone)
        git("commit", "-qm", "chore: adopt", cwd=clone)
        git("push", "-q", "origin", "chore/epicycle", cwd=clone)
        self.epc("worktree", "add", "chore/epicycle", "--take", "--repo", "plain", cwd=ws)
        self.assertTrue(hooks.is_shim(shim, "commit-msg"))

        # The branch lands and the default branch drops the file: one sync removes both.
        git("rm", "-q", "epicycle.json", cwd=clone)
        git("commit", "-qm", "chore: drop the file", cwd=clone)
        git("push", "-q", "origin", "HEAD:main", cwd=clone)
        self.epc("sync", cwd=ws)
        self.assertFalse((ws / "chore/epicycle" / "plain").exists())
        self.assertFalse(shim.exists())

    def adopted_elsewhere(self, branch: str) -> Path:
        """Pushes an epicycle.json to origin's branch of plain, which held none;
        returns the shim commit-msg of plain."""
        clone = self.scratch("plain")
        git("switch", "-q", branch, cwd=clone)
        shutil.copy(self.ws / "main" / "app" / "epicycle.json", clone)
        git("add", "epicycle.json", cwd=clone)
        git("commit", "-qm", "chore: adopt", cwd=clone)
        git("push", "-q", "origin", branch, cwd=clone)
        shim = self.ws / "main" / "plain" / ".git" / "hooks" / "commit-msg"
        self.assertFalse(shim.exists())
        return shim

    def plain_feature(self) -> None:
        """A workspace whose repo plain, without epicycle.json, has the feature feat/x."""
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        self.epc("worktree", "add", "feat/x", "--repo", "plain", cwd=ws)

    def test_epc_worktree_add_take_turns_the_shims_on_where_the_branch_gained_epicycle_json(
        self,
    ) -> None:
        self.plain_feature()
        self.publish(self.ws / "feat/x" / "plain")
        shim = self.adopted_elsewhere("feat/x")
        self.epc("worktree", "add", "feat/x", "--take", "--repo", "plain", cwd=self.ws)
        self.assertTrue(hooks.is_shim(shim, "commit-msg"))

    def test_epc_worktree_merge_turns_the_shims_on_where_the_base_gained_epicycle_json(
        self,
    ) -> None:
        self.plain_feature()
        shim = self.adopted_elsewhere("main")
        self.epc("worktree", "merge", "feat/x", "--repo", "plain", cwd=self.ws)
        self.assertTrue((self.ws / "feat/x" / "plain" / "epicycle.json").is_file())
        self.assertTrue(hooks.is_shim(shim, "commit-msg"))

    def test_matching_the_shims_waits_for_a_command_that_makes_the_repo_use_the_kit(self) -> None:
        self.plain_feature()
        primary = self.ws / "main" / "plain"
        match = (
            f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
            "from epicycle import config, workspace\n"
            "sys.exit('; '.join(workspace.match_shims(config.load_workspace(sys.argv[1]))) or None)"
        )
        with mock.patch.dict(os.environ, self.env, clear=True):
            with harness.alone(self.ws):
                with contextlib.redirect_stdout(io.StringIO()):
                    hooks.write_shims(primary)
                matching = subprocess.Popen(
                    [sys.executable, "-B", "-c", match, self.ws],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                assert matching.stderr is not None
                # Ends at the line naming the wait, or at the end of a run that waits for nothing.
                matching.stderr.readline()
                shutil.copy(self.ws / "main" / "app" / "epicycle.json", primary)
            err = matching.communicate()[1]
        self.assertEqual(matching.returncode, 0, err)
        self.assertTrue(hooks.is_shim(primary / ".git" / "hooks" / "commit-msg", "commit-msg"))

    def test_a_failing_setup_leaves_the_worktree_in_place_and_exits_non_zero(self) -> None:
        self.epc(
            "clone",
            self.remote("app", setup='test "$(basename "$(dirname "$PWD")")" = main'),
            "--dir",
            "ws",
            cwd=self.outside,
        )
        stderr = self.refused("feat/x", cwd=self.ws)
        feature = self.ws / "feat/x" / "app"
        self.assertIn(f"checkout.setup exited 1 in {feature}", stderr)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_worktree_add_without_repo_takes_the_repo_holding_the_current_directory_and_refuses_at_the_root_of_a_workspace_of_several_repos(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", cwd=ws / "main" / "lib")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "lib"), "feat/x")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "")
        self.assertEqual(
            self.refused("feat/y", cwd=ws),
            "epc worktree add: takes --repo <name> outside a checkout of a workspace of several "
            "repos: app, lib\n",
        )
        self.assertFalse((ws / "feat/y").exists())

    def test_epc_worktree_add_refuses_an_existing_branch_checked_out_in_another_worktree_before_adding_any(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        lib = ws / "main" / "lib"
        git("branch", "feat/x", cwd=lib)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            ws / "feat/y" / "lib",
            "feat/x",
            cwd=lib,
        )
        stderr = self.refused("feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
        self.assertIn(f"feat/x of lib has its worktree at {ws / 'feat/y' / 'lib'}", stderr)
        self.assertIn("`epc convert --worktrees`", stderr)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_worktree_add_of_an_existing_branch_writes_a_base_it_lacks_and_refuses_another_base(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        epc_branch(primary, "feat/x")
        self.epc("worktree", "add", "feat/x", "--base", "main", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "main")
        epc_branch(primary, "feat/y")
        git("config", "branch.feat/y.epicycleBase", "feat/x", cwd=primary)
        self.assertEqual(
            self.refused("feat/y", "--base", "main", cwd=ws),
            "epc worktree add: feat/y of app holds the base feat/x; a branch keeps its base\n",
        )
        self.assertFalse((ws / "feat/y").exists())

    def test_a_later_epc_worktree_add_of_another_repo_takes_the_features_base(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--repo", "app", "--base", "feat/x", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--repo", "lib", cwd=ws)
        self.epc("worktree", "add", "feat/x", "--repo", "lib", cwd=ws)
        lib = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", lib), "main")
        # lib held no feat/x when feat/y joined it: its base is the default branch.
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", lib), "main")

    def test_epc_worktree_add_skips_a_repo_whose_feature_worktree_is_already_on_the_branch_unless_base_names_another(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        head = self.head("HEAD", ws / "feat/x" / "app")
        result = self.epc("worktree", "add", "feat/x", "--repo", "app,lib", cwd=ws)
        self.assertIn(f"epc: {ws / 'feat/x' / 'app'} is on feat/x already\n", result.stdout)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "lib"), "feat/x")
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), head)
        for args in ((), ("--base", "main")):
            with self.subTest(args=args):
                result = self.epc("worktree", "add", "feat/x", "--repo", "app", *args, cwd=ws)
                self.assertEqual(
                    result.stdout, f"epc: {ws / 'feat/x' / 'app'} is on feat/x already\n"
                )
        git("branch", "feat/w", cwd=ws / "main" / "app")
        self.assertEqual(
            self.refused("feat/x", "--repo", "app", "--base", "feat/w", cwd=ws),
            f"epc worktree add: feat/x of app is checked out in {ws / 'feat/x' / 'app'}\n",
        )

    def test_epc_worktree_add_starts_a_new_branch_from_its_own_repos_default_branch_beside_another_repos_held_base(
        self,
    ) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")
        tip = self.push_commit("lib", "develop", "develop.txt")
        run("git", "symbolic-ref", "HEAD", "refs/heads/develop", cwd=lib)
        self.epc("repo", "add", lib, cwd=ws)
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.epc("worktree", "add", "feat/x", "--repo", "lib", cwd=ws)
        primary = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "develop")
        self.assertEqual(self.head("feat/x", primary), tip)
        self.push_commit("app", "feat/w")
        self.epc("worktree", "add", "feat/y", "--repo", "app", "--base", "feat/w", cwd=ws)
        git("branch", "feat/w", cwd=primary)
        self.epc("worktree", "add", "feat/y", "--repo", "lib", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", primary), "develop")
        self.assertEqual(self.head("feat/y", primary), tip)

    def test_epc_worktree_add_base_starts_from_origins_branch_of_that_name(self) -> None:
        ws = self.workspace("app")
        tip = self.push_commit("app")
        self.epc("worktree", "add", "feat/x", "--base", "main", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)
        self.assertNotEqual(self.head("main", ws / "main" / "app"), tip)

    def test_epc_worktree_add_takes_a_base_branch_only_origin_holds(self) -> None:
        ws = self.workspace("app", "lib")
        tip = self.push_commit("lib", "feat/w")
        self.epc("worktree", "add", "feat/z", "--repo", "lib", "--base", "feat/w", cwd=ws)
        lib = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/z.epicycleBase", lib), "feat/w")
        self.assertEqual(self.head("feat/z", lib), tip)

    def test_epc_worktree_add_starts_a_stacked_feature_from_its_local_parent_ahead_of_origin(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.push_commit("app", "feat/w")
        primary = ws / "main" / "app"
        git("fetch", "-q", "origin", cwd=primary)
        git("branch", "feat/w", "origin/feat/w", cwd=primary)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            ws / "feat/w" / "app",
            "feat/w",
            cwd=primary,
        )
        (ws / "feat/w" / "app" / "local.txt").write_text("local\n")
        git("add", "-A", cwd=ws / "feat/w" / "app")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "feat: local",
            cwd=ws / "feat/w" / "app",
        )
        self.epc("worktree", "add", "feat/y", "--base", "feat/w", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/y" / "app"), self.head("feat/w", primary))

    def refused_untouched(self, branch: str, ws: Path) -> str:
        """The refusal of epc worktree add, having made no branch, worktree or folder."""

        def state() -> tuple[object, ...]:
            paths = sorted(p for p in ws.rglob("*") if ".git" not in p.parts)
            listed = git("worktree", "list", cwd=ws / "main" / "app")
            return self.branches(ws), listed, paths

        before = state()
        refused = self.refused(branch, cwd=ws)
        self.assertEqual(state(), before)
        return refused

    def test_epc_worktree_add_refuses_a_branch_folder_that_nests_with_another_matches_it_ignoring_case_or_is_under_main(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/a", cwd=ws)
        self.epc("worktree", "add", "fix/deep/b", cwd=ws)
        for branch, named in (
            ("feat/a/b", "branch feat/a;"),
            ("fix/deep", "branch fix/deep/b;"),
            ("Feat/y", "branch feat/a;"),
            ("feat/A", "branch feat/a;"),
            ("main/x", "'main/x'"),
            ("Main/x", "'Main/x'"),
        ):
            with self.subTest(branch=branch):
                self.assertIn(named, self.refused_untouched(branch, ws))

    def test_epc_worktree_add_refuses_a_branch_folder_where_the_root_holds_a_checkout_a_file_or_a_symlink(
        self,
    ) -> None:
        ws = self.workspace("app")
        run("git", "init", "-q", ws / "docs", cwd=ws)
        (ws / "test").write_text("mine\n")
        self.assertIn(f"the checkout {ws / 'docs'};", self.refused_untouched("docs/x", ws))
        self.assertIn(f"the file {ws / 'test'};", self.refused_untouched("test/x", ws))
        (ws / "perf").symlink_to(self.outside)
        self.assertIn(f"the symlink {ws / 'perf'};", self.refused_untouched("perf/x", ws))
        self.assertFalse((self.outside / "x").exists())
        self.assertEqual((ws / "test").read_text(), "mine\n")

    def test_epc_worktree_add_names_the_added_checkout_whose_epicycle_json_the_kit_refuses_and_keeps_it(
        self,
    ) -> None:
        ws, feature = self.feature()
        (feature / "epicycle.json").write_text("{")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: break the config",
            cwd=feature,
        )
        task = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        stderr = self.refused("app#1.1", "feat/x", cwd=ws, command="task", action="start")
        self.assertIn(f"epc task start: cannot run checkout.setup in {task}: ", stderr)
        self.assertNotIn("warning", stderr)
        self.assertEqual(git("branch", "--show-current", cwd=task), "task/feat/x/app-1.1")

    def test_epc_worktree_add_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        self.assertEqual(
            self.refused("feat/x", cwd=self.outside),
            "epc worktree add: runs inside a workspace; run `epc setup`\n",
        )

    def test_epc_worktree_add_on_a_feature_whose_epicycle_json_holds_a_check_gives_no_warning(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task()
        (checkout / "epicycle.json").write_text(json.dumps({"check": "true"}))
        git("add", "epicycle.json", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: take epicycle", cwd=checkout)
        self.epc("task", "finish", "plain#1.1", "feat/x", "-m", "feat: take epicycle", cwd=ws)
        result = self.epc("task", "start", "plain#1.2", "feat/x", cwd=ws)
        self.assertEqual(result.stderr, "")
        self.assertTrue(
            (ws / ".tasks" / "feat/x" / "plain-1.2" / "plain" / "epicycle.json").is_file()
        )


class WorktreeTakeTest(WorktreeTestCase):
    def take(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.epc("worktree", "add", "feat/x", *args, "--take", cwd=self.ws)

    def test_epc_worktree_add_take_fast_forwards_a_local_feature_branch_origins_holds_ahead(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("branch", "feat/x", cwd=primary)
        held = self.head("feat/x", primary)
        tip = self.push_commit("app", "feat/x")
        self.take()
        self.assertEqual(self.head("feat/x", primary), tip)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleStart", primary), held)

    def test_epc_worktree_add_take_refuses_a_local_branch_it_did_not_start_holding_commits_origins_lacks(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        local = git("commit-tree", "main^{tree}", "-p", "main", "-m", "feat: local", cwd=primary)
        git("branch", "feat/x", local, cwd=primary)
        self.push_commit("app", "feat/x")
        stderr = self.refused("feat/x", "--take", cwd=ws)
        self.assertIn(" 1 of its commits ", stderr)
        self.assertIn(f"`git -C {primary} branch -D feat/x`", stderr)
        self.assertIn("`epc worktree add feat/x --take`", stderr)
        self.assertEqual(self.head("feat/x", primary), local)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_worktree_add_take_fast_forwards_the_feature_worktree_a_stale_branch_has_checked_out(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        tip = self.advance()
        out = self.take().stdout
        self.assertIn(
            f"git -C {feature} merge -q --ff-only --no-overwrite-ignore refs/remotes/origin/feat/x\n",
            out,
        )
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")

    def test_epc_worktree_add_take_keeps_a_local_feature_branch_ahead_of_origins(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.commit(feature, "ahead.txt")
        head = self.head("HEAD", feature)
        out = self.take().stdout
        self.assertEqual(out, f"epc: {feature} is on feat/x already\n")
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_add_take_refuses_a_local_feature_branch_diverged_from_origins_naming_the_commits_origin_lacks_and_the_fix(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.commit(feature, "local.txt")
        head = self.head("HEAD", feature)
        self.advance()
        primary = ws / "main" / "app"
        self.assertEqual(
            self.refused("feat/x", "--take", cwd=ws),
            f"epc worktree add: feat/x and origin/feat/x diverged: feat/x holds {head[:12]}, which "
            f"origin's lacks; the user runs `git -C {primary} "
            f"branch feat/x-local feat/x` to keep them, then `git -C {feature} reset --keep origin/feat/x` "
            "to move feat/x back; their change "
            "comes back through a task\n",
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_add_take_refuses_a_local_branch_without_a_worktree_diverged_from_origins_naming_its_move_in_the_primary(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        local = git("commit-tree", "main^{tree}", "-p", "main", "-m", "feat: local", cwd=primary)
        epc_branch(primary, "feat/x", local)
        self.push_commit("app", "feat/x")
        self.assertEqual(
            self.refused("feat/x", "--take", cwd=ws),
            f"epc worktree add: feat/x and origin/feat/x diverged: feat/x holds {local[:12]}, which "
            f"origin's lacks; the user runs `git -C {primary} "
            f"branch feat/x-local feat/x` to keep them, then `git -C {primary} branch -f feat/x "
            "origin/feat/x` to move feat/x back; their change comes back through a task\n",
        )
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_worktree_add_take_refuses_to_fast_forward_a_feature_worktree_holding_uncommitted_changes(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.advance()
        head = self.head("HEAD", feature)
        (feature / "draft.txt").write_text("draft\n")
        self.assertEqual(
            self.refused("feat/x", "--take", cwd=ws),
            f"epc worktree add: {feature} holds uncommitted changes; the user moves or discards the changes: draft.txt\n",
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_add_take_refuses_a_branch_sharing_no_commit_with_its_base_naming_base(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        root = git("commit-tree", "main^{tree}", "-m", "feat: unrelated", cwd=primary)
        git("push", "-q", "origin", f"{root}:refs/heads/feat/x", cwd=primary)
        self.assertEqual(
            self.refused("feat/x", "--take", cwd=ws),
            "epc worktree add: origin/feat/x shares no commit with its base main; run "
            "`epc worktree add feat/x --base <branch> --take`, naming the base it grew from\n",
        )
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_worktree_add_take_starts_the_branch_in_a_chosen_repo_whose_origin_lacks_it(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        tip = self.push_commit("app", "feat/x")
        self.take("--repo", "app,lib")
        lib, primary = ws / "feat/x" / "lib", ws / "main" / "lib"
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)
        self.assertEqual(git("branch", "--show-current", cwd=lib), "feat/x")
        self.assertEqual(self.head("HEAD", lib), self.head("origin/main", primary))
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleStart", primary),
            self.head("origin/main", primary),
        )
        self.assertEqual(self.branch_config("branch.feat/x.remote", primary), "")

    def test_epc_worktree_add_take_refuses_a_branch_no_chosen_repos_origin_holds_adding_nothing(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        before = sorted(ws.iterdir())
        self.assertEqual(
            self.refused("feat/x", "--repo", "app,lib", "--take", cwd=ws),
            "epc worktree add: origin holds no feat/x in app, lib; start it without --take: "
            "epc worktree add feat/x --repo app,lib\n",
        )
        self.assertEqual(sorted(ws.iterdir()), before)
        self.assertEqual(self.branches(ws), ["main"])


class WorktreeAddItemTest(WorktreeTestCase):
    def hosted(self, *names: str) -> Path:
        ws = self.workspace(*names)
        data = json.loads((ws / "epicycle.json").read_text())
        for name in names:
            data["repos"][name]["remotes"]["origin"] = f"https://github.com/example/{name}.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        for name in names:
            self.host.repo(f"example/{name}")
            self.host.permission(f"example/{name}", "alice", "write")
            self.host.permission(f"example/{name}", "mallory", "read")
        self.env = dict(self.env, **self.host.env())
        return ws

    def based(self) -> tuple[Path, str]:
        """Returns the head of feat/w."""
        ws = self.hosted("app")
        self.epc("worktree", "add", "feat/w", cwd=ws)
        self.commit(ws / "feat/w" / "app", "base.txt")
        self.host.issue(
            "example/app",
            12,
            "alice",
            title="`feat/x`: a feature",
            body="- Base: `feat/w`\n\n## Tasks\n\n- [ ] `#12.1` First: Planned",
        )
        return ws, self.head("refs/heads/feat/w", ws / "main" / "app")

    def folders(self, ws: Path) -> list[str]:
        return sorted(entry.name for entry in ws.iterdir())

    def test_epc_worktree_add_12_adds_the_worktree_of_the_branch_its_title_names_at_the_base_its_base_line_names(
        self,
    ) -> None:
        ws, tip = self.based()
        self.epc("worktree", "add", "12", cwd=ws)
        feature = ws / "feat/x" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleBase", ws / "main" / "app"), "feat/w"
        )

    def test_epc_worktree_add_run_again_writes_the_base_line_a_stopped_run_left_out(self) -> None:
        ws = self.hosted("app")
        for branch, base in (("feat/w", "main"), ("feat/x", "feat/w")):
            self.epc("worktree", "add", branch, "--base", base, cwd=ws)
        self.host.issue("example/app", 12, "alice", title="`feat/x`: a feature", body="Text")
        self.epc("worktree", "add", "feat/x", "--base", "feat/w", cwd=ws)
        body = self.host.answers["/repos/example/app/issues/12"]["body"]
        self.assertIn("- Base: `feat/w`", body)

    def test_epc_worktree_add_of_an_item_refuses_each_unusable_item_adding_no_worktree(
        self,
    ) -> None:
        ws = self.hosted("app")
        self.host.issue("example/app", 11, "alice", title="`feat/x`: a feature")
        self.host.issue("example/app", 12, "alice", title="`feat/x`: a feature", state="closed")
        self.host.pull("example/app", 13, "alice", head="feat/x", body="- Closes #11")
        self.host.pull("example/app", 14, "alice", head="feat/x")
        self.host.issue("example/app", 15, "mallory", title="`feat/x`: a feature")
        self.host.issue("example/app", 16, "alice", title="A plain issue")
        before = self.folders(ws)
        for item, shown, said in (
            (
                "16",
                "an issue whose title names no branch",
                "the title of example/app#16 names no branch; title it "
                '"`<type>/<slug>`: <summary>"',
            ),
            (
                "12",
                "a closed issue",
                "example/app#12 is closed; a feature worktree takes an open feature issue: reopen example/app#12",
            ),
            ("13", "a PR closing an issue", "example/app#13 is a PR; run `epc worktree add 11`"),
            (
                "14",
                "a PR naming no issue",
                "example/app#14 is a PR; name its feature issue, or run `epc worktree add feat/x`",
            ),
            (
                "15",
                "an issue of an author outside the core trust level",
                "example/app#15 issue open mallory: opened by an author outside the core trust level; "
                "epc takes no branch from its title",
            ),
            (
                "99",
                "an issue the host lacks, naming the qualified form",
                "example/app holds no issue 99: name the feature issue, or run "
                "`epc worktree add <owner>/<repo>#99`",
            ),
            (
                "example/other#12",
                "a repo the workspace lacks",
                "the workspace holds no repo whose origin is example/other; it holds "
                "example/app; run `epc repo add <url>`",
            ),
        ):
            with self.subTest(shown):
                self.assertEqual(self.refused(item, cwd=ws), f"epc worktree add: {said}\n")
                self.assertEqual(self.folders(ws), before)

    def test_epc_worktree_add_12_base_main_refuses_where_the_base_line_names_another_base(
        self,
    ) -> None:
        ws, _ = self.based()
        self.assertEqual(
            self.refused("12", "--base", "main", cwd=ws),
            "epc worktree add: the base of example/app#12 is feat/w; pass --base feat/w\n",
        )
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_worktree_add_of_an_item_in_a_several_repo_workspace_refuses_with_a_fix_epc_takes(
        self,
    ) -> None:
        ws = self.hosted("app", "lib")
        app = ws / "main" / "app"
        self.host.issue("example/app", 11, "alice", title="`feat/x`: a feature")
        self.host.issue("example/app", 12, "alice", title="`feat/y`: a feature")
        self.host.issue("example/lib", 12, "alice", title="`feat/x`: a feature")
        self.host.pull("example/app", 13, "alice", head="feat/x", body="- Closes #11")
        self.host.pull("example/lib", 13, "alice", head="feat/x", body="- Closes #11")
        self.host.pull("example/lib", 14, "alice", head="feat/x")
        before = self.folders(ws)
        for shown, args, cwd, said in (
            (
                "an issue of the checkout's repo with --repo naming another",
                ("12", "--repo", "lib"),
                app,
                "12 names example/app#12 of this checkout's repo app, and --repo names "
                "lib; run `epc worktree add 12`, or `epc worktree add example/lib#12`",
            ),
            (
                "two repo names",
                ("12", "--repo", "app,lib"),
                ws,
                "an issue or PR names one repo; pass one --repo: app,lib names 2",
            ),
            (
                "an empty repo name",
                ("12", "--repo", "lib,"),
                ws,
                "--repo takes repo names separated by commas; it holds an empty one: lib,",
            ),
            (
                "a PR under --repo that closes an issue",
                ("13", "--repo", "lib"),
                ws,
                "example/lib#13 is a PR; run `epc worktree add example/lib#11`",
            ),
            (
                "a PR under --repo that names no issue",
                ("14", "--repo", "lib"),
                ws,
                "example/lib#14 is a PR; name its feature issue, or run "
                "`epc worktree add feat/x --repo lib`",
            ),
            (
                "a qualified PR that closes an issue",
                ("example/lib#13",),
                app,
                "example/lib#13 is a PR; run `epc worktree add example/lib#11`",
            ),
            (
                "a PR's URL that names no issue",
                ("https://github.com/example/lib/pull/14",),
                app,
                "example/lib#14 is a PR; name its feature issue, or run "
                "`epc worktree add feat/x --repo lib`",
            ),
        ):
            with self.subTest(shown):
                self.assertEqual(self.refused(*args, cwd=cwd), f"epc worktree add: {said}\n")
                self.assertEqual(self.folders(ws), before)
        with self.subTest("each fix naming an item reaches epc with it through sh -c"):
            stub = self.dir / "stub"
            stub.mkdir()
            (stub / "epc").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            (stub / "epc").chmod(0o755)
            env = dict(self.env, PATH=f"{stub}:{self.env['PATH']}")
            fixes = []
            for args in (("13",), ("example/lib#13",), ("12", "--repo", "lib")):
                fixes += re.findall(r"epc worktree add [^\s,;`]+", self.refused(*args, cwd=app))
            self.assertEqual(
                fixes,
                [
                    "epc worktree add 11",
                    "epc worktree add example/lib#11",
                    "epc worktree add 12",
                    "epc worktree add example/lib#12",
                ],
            )
            for fix in fixes:
                with self.subTest(fix=fix):
                    self.assertEqual(
                        run("sh", "-c", fix, cwd=ws, env=env).stdout.split(), fix.split()[1:]
                    )
            self.assertEqual(self.folders(ws), before)

    def test_epc_worktree_add_owner_repo_12_adds_the_worktree_in_the_repo_whose_origin_is_owner_repo(
        self,
    ) -> None:
        ws = self.hosted("app", "lib")
        self.host.issue("example/lib", 12, "alice", title="`feat/x`: a feature")
        self.epc("worktree", "add", "example/lib#12", cwd=ws / "main" / "app")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "lib"), "feat/x")
        self.assertEqual(
            git("rev-parse", "--abbrev-ref", "HEAD", cwd=ws / "feat/x" / "app"), "HEAD"
        )

    def test_epc_worktree_add_take_gives_a_taken_branch_the_base_its_feature_issues_base_line_names_the_merge_base_with_that_base_as_its_start_commit_and_origins_branch_as_its_upstream(
        self,
    ) -> None:
        ws, tip = self.based()
        primary = ws / "main" / "app"
        taken = git(
            "commit-tree", "feat/w^{tree}", "-p", "feat/w", "-m", "feat: taken work", cwd=primary
        )
        git("push", "-q", "origin", f"{taken}:refs/heads/feat/x", cwd=primary)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "feat: more base",
            cwd=ws / "feat/w" / "app",
        )
        self.epc("worktree", "add", "feat/x", "--take", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), taken)
        for key, value in (
            ("epicycleBase", "feat/w"),
            ("epicycleStart", tip),
            ("remote", "origin"),
            ("merge", "refs/heads/feat/x"),
        ):
            with self.subTest(key=key):
                self.assertEqual(self.branch_config(f"branch.feat/x.{key}", primary), value)

    def test_epc_worktree_add_feat_x_reads_the_base_line_of_feat_xs_open_feature_issue(
        self,
    ) -> None:
        ws, tip = self.based()
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleBase", ws / "main" / "app"), "feat/w"
        )


class PeerTest(WorktreeTestCase):
    def peer_lock(self, checkout: Path) -> str | None:
        """Returns None where the worktree holds no lock."""
        listed = git("worktree", "list", "--porcelain", cwd=checkout).split("\n\n")
        entry = next(item for item in listed if item.startswith(f"worktree {checkout}\n"))
        locks = [line for line in entry.splitlines() if line.startswith("locked")]
        return locks[0].partition(" ")[2] if locks else None

    def test_epc_worktree_add_in_a_several_repo_workspace_puts_each_unnamed_repo_in_the_feature_folder_detached_at_origins_default_branch_locked_with_the_reason_epicycle_peer_and_runs_its_setup(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        tips = {repo: self.push_commit(repo) for repo in ("lib", "docs")}
        self.log.unlink()
        out = self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws).stdout
        for repo in ("lib", "docs"):
            peer = ws / "feat/x" / repo
            with self.subTest(repo=repo):
                self.assertIn(f"epc: added the peer {peer} at origin/main", out)
                self.assertEqual(git("branch", "--show-current", cwd=peer), "")
                self.assertEqual(self.head("HEAD", peer), tips[repo])
                self.assertEqual(self.peer_lock(peer), "epicycle peer")
        self.assertEqual(
            sorted(self.log.read_text().splitlines()),
            sorted(f"setup {ws / 'feat/x' / repo}" for repo in ("app", "lib", "docs")),
        )

    def test_epc_task_start_fills_the_task_folder_with_the_feature_folders_other_repos_at_the_feature_folders_heads_locked_as_peers(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
        self.commit(ws / "feat/x" / "lib")
        self.push_commit("docs")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        task = ws / ".tasks" / "feat/x" / "app-1.1"
        self.assertEqual(sorted(p.name for p in task.iterdir()), ["app", "docs", "lib"])
        for repo in ("lib", "docs"):
            with self.subTest(repo=repo):
                self.assertEqual(
                    self.head("HEAD", task / repo), self.head("HEAD", ws / "feat/x" / repo)
                )
                self.assertEqual(git("branch", "--show-current", cwd=task / repo), "")
                self.assertEqual(self.peer_lock(task / repo), "epicycle peer")

    def test_epc_worktree_add_take_takes_a_branch_patch_1_that_origin_holds_into_a_clean_peer_tracking_it(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.push_commit("app", "patch-1")
        tip = self.push_commit("lib", "patch-1")
        self.epc("worktree", "add", "patch-1", "--repo", "app", "--take", cwd=ws)
        lib = ws / "patch-1" / "lib"
        out = self.epc("worktree", "add", "patch-1", "--repo", "lib", "--take", cwd=ws).stdout
        self.assertIn(f"epc: put the peer {lib} on patch-1 from origin/patch-1", out)
        self.assertEqual(git("branch", "--show-current", cwd=lib), "patch-1")
        self.assertEqual(self.head("HEAD", lib), tip)
        self.assertIsNone(self.peer_lock(lib))
        self.assertEqual(self.branch_config("branch.patch-1.remote", lib), "origin")
        self.assertEqual(self.branch_config("branch.patch-1.merge", lib), "refs/heads/patch-1")

    def test_epc_worktree_add_puts_a_clean_peer_on_the_features_branch_and_unlocks_it(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        lib = ws / "feat/x" / "lib"
        (lib / "draft.txt").write_text("draft\n")
        self.assertEqual(
            self.refused("feat/x", "--repo", "lib", cwd=ws),
            f"epc worktree add: the peer {lib} holds uncommitted changes; the user discards the changes: draft.txt\n",
        )
        (lib / "draft.txt").unlink()
        out = self.epc("worktree", "add", "feat/x", "--repo", "lib", cwd=ws).stdout
        self.assertIn(f"epc: put the peer {lib} on the new branch feat/x from main", out)
        self.assertEqual(git("branch", "--show-current", cwd=lib), "feat/x")
        self.assertIsNone(self.peer_lock(lib))
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleBase", ws / "main" / "lib"), "main"
        )
        self.assertEqual(git("status", "--porcelain", cwd=lib), "")

    def test_epc_worktree_add_and_remove_refuse_a_peer_holding_work_of_its_own(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        lib = ws / "feat/x" / "lib"

        def kept() -> None:
            self.assertEqual(self.peer_lock(lib), "epicycle peer")
            self.assertTrue((ws / "feat/x" / "app").is_dir())

        with self.subTest("uncommitted changes, which the user discards"):
            (lib / "draft.txt").write_text("draft\n")
            refusal = f"the peer {lib} holds uncommitted changes; the user discards the changes: draft.txt\n"
            self.assertIn(refusal, self.refused("feat/x", cwd=ws, action="remove"))
            self.assertEqual(
                self.refused("feat/x", "--repo", "lib", cwd=ws), f"epc worktree add: {refusal}"
            )
            self.assertTrue((lib / "draft.txt").exists())
            kept()
        (lib / "draft.txt").unlink()
        self.commit(lib)
        head = self.head("HEAD", lib)
        with self.subTest("commits no branch holds, on add, naming git branch"):
            self.assertEqual(
                self.refused("feat/x", "--repo", "lib", cwd=ws),
                f"epc worktree add: the peer {lib} holds commits no branch holds; run "
                f"`git -C {lib} branch <name>`\n",
            )
            self.assertEqual(self.head("HEAD", lib), head)
            kept()
        with self.subTest("commits no branch holds, on remove"):
            self.assertIn(
                f"the peer {lib} holds commits no branch holds",
                self.refused("feat/x", cwd=ws, action="remove"),
            )
            self.assertEqual(self.head("HEAD", lib), head)
            kept()

    def test_epc_worktree_add_peers_refuses_a_choice_other_than_the_one_the_feature_holds(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.assertEqual(
            self.refused("feat/x", "--repo", "lib", "--peers", "none", cwd=ws),
            "epc worktree add: feat/x of app holds the peers of the default, every repo; "
            "a feature keeps its peers\n",
        )
        self.assertEqual(self.peer_lock(ws / "feat/x" / "lib"), "epicycle peer")
        self.epc("worktree", "add", "feat/y", "--repo", "app", "--peers", "none", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--repo", "lib", cwd=ws)
        self.assertEqual(
            self.branch_config("branch.feat/y.epicyclePeers", ws / "main" / "lib"), "none"
        )
        self.epc("worktree", "add", "feat/y", "--repo", "docs", "--peers", "none", cwd=ws)

    def test_epc_worktree_add_peers_fills_the_folder_with_the_named_peers_alone_writes_the_choice_to_the_branch_config_and_its_task_folders_follow(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--peers", "lib", cwd=ws)
        self.assertEqual(sorted(p.name for p in (ws / "feat/x").iterdir()), ["app", "lib"])
        self.assertEqual(
            self.branch_config("branch.feat/x.epicyclePeers", ws / "main" / "app"), "lib"
        )
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.assertEqual(
            sorted(p.name for p in (ws / ".tasks" / "feat/x" / "app-1.1").iterdir()), ["app", "lib"]
        )
        self.epc("worktree", "add", "feat/y", "--repo", "app", "--peers", "none", cwd=ws)
        self.assertEqual(sorted(p.name for p in (ws / "feat/y").iterdir()), ["app"])
        self.assertEqual(
            self.branch_config("branch.feat/y.epicyclePeers", ws / "main" / "app"), "none"
        )

    def test_epc_repo_add_gives_each_open_folder_made_with_the_default_a_peer_of_the_new_repo_and_leaves_a_folder_made_with_peers_none_as_it_is(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.epc("worktree", "add", "feat/y", "--peers", "none", cwd=ws)
        self.epc("worktree", "add", "feat/z", cwd=ws)
        git("switch", "-q", "--detach", cwd=ws / "feat/z" / "app")
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        self.assertEqual(self.peer_lock(ws / "feat/z" / "lib"), "epicycle peer")
        feature, task = ws / "feat/x" / "lib", ws / ".tasks" / "feat/x" / "app-1.1" / "lib"
        for peer in (feature, task):
            with self.subTest(peer=peer):
                self.assertEqual(self.peer_lock(peer), "epicycle peer")
        self.assertEqual(self.head("HEAD", task), self.head("HEAD", feature))
        self.assertEqual(sorted(p.name for p in (ws / "feat/y").iterdir()), ["app"])

    def test_epc_repo_add_whose_setup_fails_still_gives_each_open_folder_a_peer_of_the_new_repo(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        result = self.epc("repo", "add", self.remote("lib", setup="exit 3"), cwd=ws, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"checkout.setup exited 3 in {ws / 'main' / 'lib'}", result.stderr)
        self.assertEqual(self.peer_lock(ws / "feat/x" / "lib"), "epicycle peer")

    def test_epc_repo_add_writes_the_shims_of_every_new_repo_when_a_setup_fails(self) -> None:
        ws = self.workspace("app")
        result = self.epc(
            "repo",
            "add",
            self.remote("lib", setup="exit 3"),
            self.remote("zed", setup="exit 4"),
            cwd=ws,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for repo, code in (("lib", 3), ("zed", 4)):
            with self.subTest(repo=repo):
                self.assertIn(
                    f"checkout.setup exited {code} in {ws / 'main' / repo}", result.stderr
                )
                self.assertTrue((ws / "main" / repo / ".git" / "hooks" / "pre-commit").is_file())
                self.assertIn(f"@main/{repo}/AGENTS.md", (ws / "AGENTS.md").read_text())

    def test_epc_worktree_remove_unlocks_and_removes_a_feature_folders_peers_after_their_teardown(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.log.unlink()
        out = self.epc("worktree", "remove", "feat/x", cwd=ws).stdout
        peer = ws / "feat/x" / "lib"
        self.assertIn(f"epc: removed the peer {peer}", out)
        self.assertIn(f"teardown {peer}", self.log.read_text().splitlines())
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(
            git("worktree", "list", "--porcelain", cwd=ws / "main" / "lib").count("worktree "), 1
        )

    def test_epc_worktree_add_in_a_repo_without_a_check_warns_and_adds_the_worktree(self) -> None:
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        result = self.epc("worktree", "add", "feat/x", "--repo", "plain", cwd=ws)
        self.assertEqual(
            unannounced(result.stderr),
            [
                "epc: warning: plain holds no check; declare check.feature in the "
                "workspace's entry for plain"
            ],
        )
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "plain"), "feat/x")
        self.assertEqual(self.peer_lock(ws / "feat/x" / "app"), "epicycle peer")


class WorktreeRemoveTest(WorktreeTestCase):
    def test_epc_worktree_remove_runs_teardown_then_removes_a_feature_worktree_and_its_merged_branch(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD:main", cwd=feature)
        out = self.epc("worktree", "remove", "feat/x", cwd=ws).stdout
        self.assertIn(f"epc: removed {feature} and its branch feat/x", out)
        self.assertEqual(self.log.read_text().splitlines(), [f"teardown {feature}"])
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])
        self.assertEqual(
            git("worktree", "list", "--porcelain", cwd=ws / "main" / "app").count("worktree "), 1
        )

    def test_epc_worktree_remove_removes_a_finished_task_worktree_its_task_branch_and_its_empty_folders(
        self,
    ) -> None:
        ws, feature, task = self.task()
        git("switch", "-q", "--detach", "feat/x", cwd=task)
        git("merge", "-q", "--squash", "task/feat/x/app-1.1", cwd=task)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: land task 1", cwd=task)
        git("merge", "-q", "--ff-only", self.head("HEAD", task), cwd=feature)
        self.epc("worktree", "remove", "app#1.1", cwd=feature)
        self.assertEqual(self.log.read_text().splitlines(), [f"teardown {task}"])
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertTrue(feature.is_dir())

    def test_epc_worktree_remove_keeps_a_worktree_whose_teardown_fails(self) -> None:
        self.epc("clone", self.remote("app", teardown="exit 3"), "--dir", "ws", cwd=self.outside)
        ws, feature = self.feature()
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(
            f"checkout.teardown exited 3 in {feature}: exit 3; the worktree stays", stderr
        )
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_a_commit_made_during_the_teardown_keeps_the_worktree_and_its_branch(self) -> None:
        hookless = "git -c core.hooksPath=/dev/null"
        late = f"echo late >late.txt; git add late.txt; {hookless} commit -qm 'feat: late'"
        for command in (
            ("sync",),
            ("worktree", "remove", "feat/x"),
            ("task", "finish", "app#1.1", "feat/x", "-m", "feat: land the work"),
        ):
            with self.subTest(command=command):
                self.setUp()
                if command[0] == "task":
                    ws, _, checkout = self.task()
                    branch, tip = "task/feat/x/app-1.1", self.head("HEAD", checkout)
                else:
                    ws, checkout = self.feature()
                    self.commit(checkout)
                    git("push", "-q", "-u", "origin", "feat/x", cwd=checkout)
                    self.publish(checkout, "HEAD:main")
                    branch, tip = "feat/x", None
                self.env["KIT_TEST_TEARDOWN"] = late
                result = self.epc(*command, cwd=ws, check=False)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                head = self.head("HEAD", checkout)
                self.assertEqual(git("log", "-1", "--format=%s", cwd=checkout), "feat: late")
                self.assertEqual(self.head(branch, checkout), tip or head)
                again = re.escape(" ".join(["epc", *command[:3]]))
                self.assertRegex(
                    result.stderr, rf"{checkout} .*{branch}.*{head[:12]}.*`{again}.*` again"
                )

    def test_a_worktree_another_command_removes_during_the_teardown_counts_as_removed(self) -> None:
        ws, feature = self.feature()
        self.env["KIT_TEST_TEARDOWN"] = f"cd {ws}; git -C main/app worktree remove {feature}"
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        self.assertFalse(feature.exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_an_uncommitted_file_the_teardown_leaves_keeps_the_worktree_and_an_ignored_one_does_not(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.env["KIT_TEST_TEARDOWN"] = "echo late >late.txt"
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertRegex(stderr, rf"{feature} .*late\.txt.*`epc worktree remove feat/x` again")
        self.assertIn("feat/x", self.branches(ws))
        (feature / "late.txt").unlink()
        self.env["KIT_TEST_TEARDOWN"] = "echo late >late.log"
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        self.assertFalse(feature.exists())

    def test_epc_worktree_remove_keeps_untracked_files_that_the_users_git_status_hides(
        self,
    ) -> None:
        ws, feature = self.feature()
        git("config", "status.showUntrackedFiles", "no", cwd=feature)
        (feature / "draft.txt").write_text("draft\n")
        self.assertRegex(
            self.refused("feat/x", cwd=ws, action="remove"), f"{feature} holds .*draft.txt"
        )
        self.assertTrue((feature / "draft.txt").exists())

    def test_the_rerun_epc_worktree_remove_names_removes_the_one_folder_it_kept(self) -> None:
        ws, first = self.feature("feat/a")
        ws, second = self.feature("feat/b")
        self.env["KIT_TEST_TEARDOWN"] = 'case "$PWD" in */feat/b/*) echo late >late.txt;; esac'
        stderr = self.refused("feat/a", "feat/b", cwd=ws, action="remove")
        self.assertFalse(first.exists())
        (second / "late.txt").unlink()
        del self.env["KIT_TEST_TEARDOWN"]
        self.epc(*shlex.split(re.findall("`([^`]+)`", stderr)[-1])[1:], cwd=ws)
        self.assertFalse(second.exists())

    def test_a_branch_another_worktree_has_checked_out_stays_with_that_worktree(self) -> None:
        ws, feature, task = self.task()
        branch, other = "task/feat/x/app-1.1", self.dir / "other"
        git("merge", "-q", "--ff-only", branch, cwd=feature)
        git("switch", "-q", "--detach", cwd=task)
        git("worktree", "add", "-q", other, branch, cwd=feature)
        stderr = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertRegex(
            stderr, f"{branch} .*{other}.*`git -C {ws / 'main' / 'app'} branch -D {branch}`"
        )
        self.assertFalse(task.exists())
        self.assertIn(branch, self.branches(ws))
        self.assertEqual(self.head("HEAD", other), self.head(branch, feature))

    def test_epc_worktree_remove_refuses_a_feature_worktree_holding_uncommitted_changes_naming_the_user_as_moving_or_discarding_them(
        self,
    ) -> None:
        ws, feature = self.feature()
        (feature / "README.md").write_text("staged\n")
        git("add", "README.md", cwd=feature)
        (feature / "draft.txt").write_text("draft\n")
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="remove"),
            f"epc worktree remove: {feature} holds uncommitted changes; the user moves or discards "
            f"the changes: README.md, draft.txt\n",
        )
        self.assertTrue((feature / "draft.txt").exists())
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_refuses_a_feature_branch_holding_unmerged_commits(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="remove"),
            "epc worktree remove: feat/x of app holds commits outside origin/main; merge them first\n",
        )
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_removes_a_feature_whose_commits_its_stacked_base_holds(
        self,
    ) -> None:
        ws, parent = self.feature()
        ws, child = self.feature("feat/y", "--base", "feat/x")
        self.commit(child)
        self.assertIn(
            "origin/main and its base feat/x", self.refused("feat/y", cwd=ws, action="remove")
        )
        git("merge", "-q", "--ff-only", "feat/y", cwd=parent)
        self.epc("worktree", "remove", "feat/y", cwd=ws)
        self.assertFalse((ws / "feat/y").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_worktree_remove_leaves_no_epicycle_key_of_the_features_branch_in_git_config(
        self,
    ) -> None:
        ws, _ = self.feature("feat/x", "--base", "main")
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        listed = run(
            "git",
            "config",
            "--get-regexp",
            r"^branch\.",
            cwd=ws / "main" / "app",
            env=self.env,
            check=False,
        ).stdout
        self.assertNotIn("epicycle", listed)

    def test_epc_worktree_remove_refuses_what_would_lose_task_work(self) -> None:
        ws, feature, task = self.task()

        def kept() -> None:
            self.assertTrue(task.is_dir())
            self.assertTrue(feature.is_dir())
            self.assertIn("task/feat/x/app-1.1", self.branches(ws))
            self.assertFalse(self.log.exists())

        with self.subTest("a task branch holding commits outside its feature"):
            self.assertEqual(
                self.refused("app#1.1", cwd=ws, action="remove"),
                "epc worktree remove: task app#1.1 of app is unfinished: its HEAD sits outside feat/x"
                f"{FIX}\n",
            )
            kept()
        with self.subTest("a feature holding task worktrees, naming each"):
            self.assertEqual(
                self.refused("feat/x", cwd=ws, action="remove"),
                f"epc worktree remove: feat/x holds the task worktrees {task}; run "
                "`epc worktree remove <task>` on each first\n",
            )
            kept()
        with self.subTest("a call mixing tasks and branches, naming the two forms"):
            said = (
                "epc worktree remove: a call names feature branches or one task: run `epc worktree remove <branch>...`, or "
                "`epc worktree remove <task>`, a patch's <repo>#0.1 followed by its branch\n"
            )
            for args in (("app#1.1", "feat/x"), ("feat/x", "app#1.1"), ("app#1.1", "app#1.2")):
                with self.subTest(args=args):
                    self.assertEqual(self.refused(*args, cwd=ws, action="remove"), said)
            kept()
        with self.subTest("a task folder holding uncommitted work"):
            (task / "draft.txt").write_text("draft\n")
            self.assertEqual(
                self.refused("app#1.1", cwd=ws, action="remove"),
                f"epc worktree remove: {task} holds uncommitted changes; commit or discard the changes: draft.txt\n",
            )
            self.assertTrue((task / "draft.txt").exists())
            kept()
        (task / "draft.txt").unlink()

    def test_epc_worktree_remove_refuses_an_unfinished_task_detached_at_its_feature(
        self,
    ) -> None:
        ws, _, task = self.task()
        git("switch", "-q", "--detach", "feat/x", cwd=task)
        self.assertEqual(
            self.refused("app#1.1", cwd=ws, action="remove"),
            "epc worktree remove: task app#1.1 of app is unfinished: task/feat/x/app-1.1 holds changes outside "
            f"feat/x{FIX}\n",
        )
        self.assertTrue(task.is_dir())
        self.assertIn("task/feat/x/app-1.1", self.branches(ws))

    def test_epc_worktree_remove_of_a_task_removes_its_folder_deleted_by_hand_and_its_branch(
        self,
    ) -> None:
        ws, feature, task = self.task()
        git("reset", "-q", "--hard", "feat/x", cwd=task)
        shutil.rmtree(task.parent)
        self.epc("worktree", "remove", "#1.1", cwd=ws)
        self.assertNotIn("task/feat/x/app-1.1", self.branches(ws))
        self.assertNotIn(".tasks", git("worktree", "list", "--porcelain", cwd=ws / "main" / "app"))

    def test_epc_worktree_remove_reads_a_name_without_hash_or_of_a_branch_as_a_branch(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("worktree", "add", "-q", str(ws / "1.2" / "app"), "-b", "1.2", cwd=primary)
        git("branch", "#0.1", cwd=primary)
        self.assertIn("holds no worktree of #0.1", self.refused("#0.1", cwd=ws, action="remove"))
        self.epc("worktree", "remove", "1.2", cwd=ws)
        self.assertFalse((ws / "1.2").exists())

    def test_epc_worktree_remove_of_n_k_without_a_branch_keeps_the_tasks_folder_naming_it(
        self,
    ) -> None:
        ws, _, task = self.task()
        said = self.refused("1.1", cwd=ws, action="remove")
        self.assertIn("`epc worktree remove app#1.1`", said)
        self.assertTrue((task / ".git").is_file())

    def test_epc_worktree_remove_of_a_task_of_a_repo_the_workspace_lacks_removes_nothing(
        self,
    ) -> None:
        ws, feature, task = self.task()
        said = self.refused("web#1.1", cwd=ws, action="remove")
        self.assertIn("holds no repo web; it holds app", said)
        self.assertTrue((task / ".git").is_file())
        self.assertTrue(feature.is_dir())

    def test_epc_worktree_remove_app_0_1_fix_y_removes_the_task_folder_of_fix_y_alone(self) -> None:
        ws = self.workspace("app")
        for branch in ("fix/y", "fix/z"):
            self.epc("worktree", "add", branch, cwd=ws)
            self.epc("task", "start", "app#0.1", branch, cwd=ws)
        self.epc("worktree", "remove", "app#0.1", "fix/y", cwd=ws)
        self.assertFalse((ws / ".tasks" / "fix/y").exists())
        self.assertTrue((ws / ".tasks" / "fix/z" / "app-0.1" / "app" / ".git").exists())
        self.assertEqual(self.branches(ws), ["fix/y", "fix/z", "main", "task/fix/z/app-0.1"])

    def test_epc_worktree_remove_app_0_1_without_a_task_folder_names_nothing_to_remove(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "fix/y", cwd=ws)
        self.assertEqual(
            self.refused("app#0.1", cwd=ws, action="remove"),
            "epc worktree remove: no task folder holds app#0.1; nothing to remove\n",
        )

    def test_epc_worktree_remove_of_a_task_whose_feature_branch_is_gone_names_its_folders_feature(
        self,
    ) -> None:
        ws, feature, task = self.task()
        git("switch", "-q", "--detach", cwd=task)
        git("switch", "-q", "--detach", cwd=feature)
        git("branch", "-q", "-D", "feat/x", cwd=ws / "main" / "app")
        self.assertIn("feat/x", self.refused("app#1.1", cwd=ws, action="remove"))
        self.assertTrue((task / ".git").is_file())

    def test_epc_worktree_remove_removes_each_folder_it_empties_up_to_the_workspace_root(
        self,
    ) -> None:
        ws = self.workspace("app")
        for branch in ("fix/deep/a", "feat/deep/a", "feat/b"):
            self.epc("worktree", "add", branch, cwd=ws)
        self.epc("worktree", "remove", "fix/deep/a", cwd=ws)
        self.assertFalse((ws / "fix").exists())
        self.epc("worktree", "remove", "feat/deep/a", cwd=ws)
        self.assertFalse((ws / "feat" / "deep").exists())
        self.assertTrue((ws / "feat" / "b" / "app" / ".git").is_file())

    def test_epc_worktree_remove_of_a_feature_deleted_by_hand_removes_the_folders_left_empty(
        self,
    ) -> None:
        ws, feature = self.feature()
        shutil.rmtree(feature.parent)
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        self.assertFalse((ws / "feat").exists())

    def test_a_folder_holding_only_finders_file_counts_as_empty_on_macos_only(self) -> None:
        for platform, others, gone in (
            ("darwin", (), True),
            ("darwin", ("notes.md",), False),
            ("linux", (), False),
        ):
            with (
                self.subTest(platform=platform, others=others),
                tempfile.TemporaryDirectory() as root,
                mock.patch.object(workspace.sys, "platform", platform),
            ):
                folder = Path(root) / "feat"
                folder.mkdir()
                names = {".DS_Store", *others}
                for name in names:
                    (folder / name).touch()
                self.assertEqual(workspace.drop_folder(folder), gone)
                if not gone:
                    self.assertEqual({entry.name for entry in folder.iterdir()}, names)

    def test_epc_worktree_remove_refuses_a_feature_whose_task_folder_was_deleted_by_hand_after_a_task_start_on_another_feature(
        self,
    ) -> None:
        ws, feature, task = self.task()
        shutil.rmtree(task.parent)
        self.epc("worktree", "add", "feat/y", cwd=ws)
        self.epc("task", "start", "app#2.1", "feat/y", cwd=ws)
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="remove"),
            f"epc worktree remove: feat/x holds the task worktrees {task}; run "
            "`epc worktree remove <task>` on each first\n",
        )
        self.assertTrue(feature.is_dir())
        self.assertIn("task/feat/x/app-1.1", self.branches(ws))

    def test_epc_worktree_remove_of_a_feature_deleted_by_hand_keeps_the_other_missing_worktrees(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.epc("worktree", "add", "feat/y", cwd=ws)
        other = ws / "feat/y" / "app"
        shutil.rmtree(feature.parent)
        shutil.rmtree(other.parent)
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        listed = git("worktree", "list", "--porcelain", cwd=ws / "main" / "app")
        self.assertNotIn(f"worktree {feature}\n", listed)
        self.assertIn(f"worktree {other}\n", listed)
        self.assertEqual(self.branches(ws), ["feat/y", "main"])

    def test_epc_worktree_remove_without_an_origin_removes_a_feature_merged_into_the_local_branch(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        primary = ws / "main" / "app"
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "Merge feat/x",
            "feat/x",
            cwd=primary,
        )
        git("remote", "remove", "origin", cwd=primary)
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_worktree_remove_reports_a_failed_fetch_and_tests_against_the_local_refs(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD:main", cwd=feature)
        primary = ws / "main" / "app"
        git("remote", "set-url", "origin", str(self.dir / "missing.git"), cwd=primary)
        out = self.epc("worktree", "remove", "feat/x", cwd=ws).stdout
        self.assertIn(f"; the removal of {feature} tests against the local refs", out)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_worktree_remove_refuses_a_locked_worktree_before_any_teardown(self) -> None:
        ws, feature = self.feature()
        git("worktree", "lock", feature, cwd=ws / "main" / "app")
        self.assertIn(
            f"git holds {feature} locked; wait until its holder ends, or the user unlocks it with ",
            self.refused("feat/x", cwd=ws, action="remove"),
        )
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_names_the_refusal_of_every_repo(self) -> None:
        self.workspace("app", "lib")
        ws, _ = self.feature("feat/x", "--repo", "app", "--repo", "lib")
        for repo in ("app", "lib"):
            (ws / "feat/x" / repo / "draft.txt").write_text("draft\n")
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        for repo in ("app", "lib"):
            with self.subTest(repo=repo):
                self.assertIn(f"{ws / 'feat/x' / repo} holds uncommitted changes", stderr)

    def test_epc_worktree_remove_of_several_branches_removes_none_when_one_is_refused(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD:main", cwd=feature)
        self.epc("worktree", "add", "feat/y", cwd=ws)
        other = ws / "feat/y" / "app"
        (other / "scratch.txt").write_text("uncommitted\n")
        self.log.unlink()
        self.assertEqual(
            self.refused("feat/x", "feat/y", cwd=ws, action="remove"),
            f"epc worktree remove: {other} holds uncommitted changes; the user moves or discards the changes: scratch.txt\n",
        )
        self.assertFalse(self.log.exists())
        self.assertTrue((feature / ".git").exists())
        (other / "scratch.txt").unlink()
        self.epc("worktree", "remove", "feat/x", "feat/y", cwd=ws)
        self.assertEqual(self.branches(ws), ["main"])
        self.assertEqual(sorted(p.name for p in ws.iterdir() if p.name.startswith("feat-")), [])

    def test_epc_worktree_remove_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        self.assertEqual(
            self.refused("feat/x", cwd=self.outside, action="remove"),
            "epc worktree remove: runs inside a workspace; run `epc setup`\n",
        )


class WorktreeSubmoduleTest(WorktreeTestCase):
    """app checks the submodule vendor out in its setup."""

    ALLOW = ("-c", "protocol.file.allow=always")
    UPDATE = f"git {' '.join(ALLOW)} submodule --quiet update --init"
    LATE = "git commit -q --allow-empty -m 'feat: late'"

    def prepared(
        self,
        *others: str,
        rewritten: bool = False,
        nested: bool = False,
        shallow: bool = False,
    ) -> None:
        """rewritten: no branch of vendor's remote holds the commit app pins.
        nested: vendor holds the submodule inner, which the setup leaves out."""
        app = self.remote("app", setup=self.UPDATE + " --depth 1" * shallow)
        lib, source = self.remote("vendor", own_config=False), self.dir / "app-source"
        if nested:
            inner, vendor = self.remote("inner", own_config=False), self.dir / "vendor-source"
            git(*self.ALLOW, "submodule", "--quiet", "add", inner, "inner", cwd=vendor)
            git("commit", "-qm", "feat: add inner", cwd=vendor)
            git("push", "-q", lib, "main", cwd=vendor)
        git(*self.ALLOW, "submodule", "--quiet", "add", f"file://{lib}", "vendor", cwd=source)
        git("commit", "-qm", "feat: add vendor", cwd=source)
        git("push", "-q", app, "main", cwd=source)
        if rewritten:
            vendor = self.dir / "vendor-source"
            git("commit", "-q", "--amend", "-m", "chore: rewritten", cwd=vendor)
            git("push", "-q", "-f", lib, "main", cwd=vendor)
            git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=lib)
        self.epc("clone", app, "--dir", "ws", cwd=self.outside)
        for name in others:
            self.epc("repo", "add", self.remote(name), cwd=self.ws)

    def started(self, task: str = "app-1.1", feature: str = "feat/x") -> Path:
        if not (self.ws / feature).exists():
            self.epc("worktree", "add", feature, "--repo", "app", cwd=self.ws)
        self.epc("task", "start", task.replace("-", "#"), feature, cwd=self.ws)
        checkout = self.ws / ".tasks" / feature / task / "app"
        self.assertTrue((checkout / "vendor" / "README.md").exists())
        self.commit(checkout, f"{task}.txt")
        return checkout

    def finish(self, checkout: Path, ok: bool = True) -> str:
        task = checkout.parent.name.replace("-", "#")
        result = self.epc(
            *("task", "finish", task, "feat/x", "-m", "feat: work"), cwd=self.ws, check=False
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result.stderr

    def branch_alone(self, submodule: Path) -> None:
        git("switch", "-q", "-c", "wip", cwd=submodule)
        git("commit", "-q", "--allow-empty", "-m", "feat: only here", cwd=submodule)
        git("switch", "-q", "--detach", "HEAD~", cwd=submodule)

    def assert_removed(self, checkout: Path) -> None:
        self.assertFalse(checkout.parent.exists())
        self.assertEqual(git("branch", "--list", "task/*", cwd=self.ws / "main" / "app"), "")

    def test_a_worktree_goes_with_the_submodules_its_setup_checked_out(self) -> None:
        self.prepared()
        checkout = self.started()
        self.finish(checkout)
        self.assert_removed(checkout)
        with self.subTest("the submodule's folder emptied by hand"):
            checkout = self.started("app-1.2")
            shutil.rmtree(checkout / "vendor")
            (checkout / "vendor").mkdir()
            self.finish(checkout)
            self.assert_removed(checkout)
        with self.subTest("a feature"):
            self.epc("worktree", "add", "feat/y", cwd=self.ws)
            self.epc("worktree", "remove", "feat/y", cwd=self.ws)
            self.assertFalse((self.ws / "feat/y").exists())

    def test_a_finish_passes_where_no_branch_of_the_submodules_remote_holds_its_commit(
        self,
    ) -> None:
        self.prepared(rewritten=True)
        checkout = self.started()
        self.finish(checkout)
        self.assert_removed(checkout)

    def test_work_only_a_submodule_holds_keeps_its_task_worktree_until_it_is_gone(self) -> None:
        self.prepared()
        with self.subTest("a commit on a branch"):
            checkout = self.started()
            vendor = checkout / "vendor"
            self.branch_alone(vendor)
            self.assertIn("vendor", self.finish(checkout, ok=False))
            self.assertEqual(git("log", "-1", "--format=%s", "wip", cwd=vendor), "feat: only here")
            git("branch", "-qD", "wip", cwd=vendor)
            self.finish(checkout)
            self.assert_removed(checkout)
        with self.subTest("an untracked file its config hides"):
            checkout = self.started("app-1.2")
            vendor = checkout / "vendor"
            git("config", "status.showUntrackedFiles", "no", cwd=vendor)
            (vendor / "mine.txt").write_text("mine\n")
            self.assertIn("vendor", self.finish(checkout, ok=False))
            self.assertEqual((vendor / "mine.txt").read_text(), "mine\n")
            (vendor / "mine.txt").unlink()
            self.finish(checkout)
            self.assert_removed(checkout)
        with self.subTest("a clone with a .git of its own"):
            checkout = self.started("app-1.3")
            own = checkout / "own"
            git("clone", "-q", self.dir / "vendor.git", own, cwd=checkout)
            self.commit(checkout, "beside.txt")
            self.branch_alone(own)
            self.assertIn(str(own / ".git"), self.finish(checkout, ok=False))
            git("branch", "-qD", "wip", cwd=own)
            self.finish(checkout)
            self.assert_removed(checkout)

    def test_work_only_a_nested_submodule_holds_keeps_its_task_worktree(self) -> None:
        self.prepared(nested=True)
        with self.subTest("a branch of a clone"):
            checkout = self.started()
            inner = checkout / "vendor" / "inner"
            git("clone", "-q", self.dir / "inner.git", inner, cwd=checkout)
            self.branch_alone(inner)
            self.assertIn(str(inner / ".git"), self.finish(checkout, ok=False))
            self.assertEqual(git("log", "-1", "--format=%s", "wip", cwd=inner), "feat: only here")
            git("branch", "-qD", "wip", cwd=inner)
            self.finish(checkout)
            self.assert_removed(checkout)
        with self.subTest("a file the user's config hides"):
            checkout = self.started("app-1.2")
            run(*self.UPDATE.split(), cwd=checkout / "vendor")
            mine = checkout / "vendor" / "inner" / "mine.txt"
            mine.write_text("mine\n")
            config = self.dir / "gitconfig"
            config.write_text("[diff]\n\tignoreSubmodules = dirty\n")
            self.env = dict(self.env, GIT_CONFIG_GLOBAL=str(config))
            self.assertIn("vendor", self.finish(checkout, ok=False))
            self.assertEqual(mine.read_text(), "mine\n")

    def test_a_submodule_the_feature_moved_meanwhile_is_brought_up_by_the_command_named(
        self,
    ) -> None:
        self.prepared()
        first, second = self.started(), self.started("app-1.2")
        feature = self.ws / "feat/x" / "app"
        pin = self.push_commit("vendor")
        git(*self.ALLOW, "fetch", "-q", "origin", cwd=first / "vendor")
        git("switch", "-q", "--detach", pin, cwd=first / "vendor")
        with self.subTest("a move the task made and left uncommitted"):
            (named, _) = re.findall("`(git -C [^`]*)`", self.finish(first, ok=False))
            run(*shlex.split(named), cwd=self.dir)
            git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: move it", cwd=first)
        self.finish(first)
        self.assertEqual(git("rev-parse", "HEAD:vendor", cwd=feature), pin)
        for folder in (feature, second):
            with self.subTest(str(folder)):
                said = self.finish(second, ok=False)
                (named,) = re.findall(r"run `(git -C [^`]* submodule update vendor)`", said)
                self.assertIn(str(folder), named)
                run(*shlex.split(named), cwd=self.dir, env=dict(ENV, GIT_ALLOW_PROTOCOL="file"))
                self.assertEqual(self.head("HEAD", folder / "vendor"), pin)
        self.finish(second)
        self.assert_removed(second)

    def test_a_shallow_submodule_at_a_commit_fetched_by_its_name_goes_with_its_worktree(
        self,
    ) -> None:
        self.prepared(shallow=True)
        checkout = self.started()
        pin = self.push_commit("vendor")
        self.advance("vendor", "main")
        vendor = checkout / "vendor"
        git(*self.ALLOW, "fetch", "-q", "--depth", "1", "origin", pin, cwd=vendor)
        git("switch", "-q", "--detach", pin, cwd=vendor)
        self.commit(checkout, "beside.txt")
        self.finish(checkout)
        self.assert_removed(checkout)

    def test_epc_task_cancel_keeps_a_submodules_commit_and_drops_its_uncommitted_file(self) -> None:
        self.prepared()
        checkout = self.started("app-0.1")
        self.branch_alone(checkout / "vendor")
        (checkout / "vendor" / "mine.txt").write_text("mine\n")
        cancel = ("task", "cancel", "app#0.1", "feat/x", "--reason", "dropped")
        result = self.epc(*cancel, cwd=self.ws, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("vendor", result.stderr)
        self.assertTrue((checkout / "vendor" / "mine.txt").exists())
        git("branch", "-qD", "wip", cwd=checkout / "vendor")
        self.epc(*cancel, cwd=self.ws)
        self.assert_removed(checkout)

    def test_a_commit_a_submodule_gets_during_the_teardown_keeps_the_worktree(self) -> None:
        self.prepared()
        checkout = self.started()
        late = f"cd vendor; git switch -q -c wip; {self.LATE}; git switch -q --detach HEAD~"
        self.env = dict(self.env, KIT_TEST_TEARDOWN=late)
        self.assertIn("vendor", self.finish(checkout, ok=False))
        self.assertEqual(
            git("log", "-1", "--format=%s", "wip", cwd=checkout / "vendor"), "feat: late"
        )

    def test_the_record_of_a_deleted_peer_stays_while_its_submodule_holds_a_commit_alone(
        self,
    ) -> None:
        self.prepared("lib")
        self.epc("worktree", "add", "feat/x", "--repo", "lib", cwd=self.ws)
        peer = self.ws / "feat/x" / "app"
        self.branch_alone(peer / "vendor")
        kept = self.admin_of(peer) / "modules" / "vendor"
        shutil.rmtree(peer)
        result = self.epc("sync", cwd=self.ws, check=False)
        self.assertIn(str(kept), result.stdout + result.stderr)
        self.assertEqual(result.returncode, 1, result.stdout)
        git(f"--git-dir={kept}", f"--work-tree={kept}", "branch", "-qD", "wip", cwd=self.ws)
        self.epc("sync", cwd=self.ws)
        self.assertTrue((peer / "vendor" / "README.md").exists())


class WorktreeRemoveClosedPullTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.epc("worktree", "add", "feat/x")
        self.checkout = self.ws / "feat/x" / "repo"
        self.head = self.commit(self.checkout, "feat: x")

    def branches(self) -> list[str]:
        return host_git(
            "branch", "--format=%(refname:short)", cwd=self.ws / "main" / "repo"
        ).splitlines()

    def test_epc_worktree_remove_removes_a_branch_whose_pr_closed_unmerged(self) -> None:
        self.host.pull(
            "owner/repo", 40, "alice", head="feat/x", state="closed", title="feat: x", sha=self.head
        )
        run = self.epc("worktree", "remove", "feat/x")
        self.assertIn(
            f"epc: dropping feat/x of repo at {self.head}, its PR owner/repo#40 closed unmerged\n",
            run.stdout,
        )
        self.assertFalse((self.ws / "feat/x").exists())
        self.assertEqual(self.branches(), ["main"])

    def test_epc_worktree_remove_refuses_a_branch_holding_commits_past_its_closed_prs_head_naming_them(
        self,
    ) -> None:
        self.host.pull(
            "owner/repo", 40, "alice", head="feat/x", state="closed", title="feat: x", sha=self.head
        )
        later = self.commit(self.checkout, "feat: later", name="later.txt")
        primary = self.ws / "main" / "repo"
        run = self.epc("worktree", "remove", "feat/x", ok=False)
        self.assertEqual(
            run.stderr,
            f"epc worktree remove: feat/x holds the commits {later[:12]} past the head "
            f"{self.head[:12]} of owner/repo#40, closed unmerged; open a PR for the commits, or "
            f"run `git -C {primary} worktree remove {self.checkout}`, then "
            f"`git -C {primary} branch -D feat/x`\n",
        )
        self.assertEqual(self.branches(), ["feat/x", "main"])

    def test_epc_sync_keeps_a_folder_whose_pr_closed_unmerged(self) -> None:
        self.host.pull(
            "owner/repo", 40, "alice", head="feat/x", state="closed", title="feat: x", sha=self.head
        )
        self.epc("sync")
        self.assertTrue((self.checkout / ".git").exists())
        self.assertEqual(self.branches(), ["feat/x", "main"])

    def test_epc_worktree_remove_refuses_unmerged_commits_of_a_branch_whose_pr_is_open_or_absent(
        self,
    ) -> None:
        for state in (None, "open"):
            with self.subTest(state=state):
                if state:
                    self.host.pull(
                        "owner/repo",
                        40,
                        "alice",
                        head="feat/x",
                        state=state,
                        title="feat: x",
                        sha=self.head,
                    )
                run = self.epc("worktree", "remove", "feat/x", ok=False)
                self.assertEqual(
                    run.stderr,
                    "epc worktree remove: feat/x of repo holds commits outside origin/main; "
                    "merge them first\n",
                )
                self.assertEqual(self.branches(), ["feat/x", "main"])


class ForkSyncTest(HostCase):
    SYNC = f"/repos/{REPO}/merge-upstream"

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary = self.ws / "main" / "repo"
        self.origin, self.upstream = (
            self.ws / ".remotes" / "repo.git",
            self.ws / ".remotes" / "up.git",
        )
        host_git("clone", "-q", "--bare", str(self.origin), str(self.upstream), cwd=self.ws)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"]["upstream"] = "https://github.com/up/repo.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host_git("remote", "add", "upstream", str(self.upstream), cwd=self.primary)
        self.host.repo(REPO, parent="up/repo")
        self.host.fork_remotes(REPO, self.origin, self.upstream)

    def advance(self, remote: Path, name: str) -> str:
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "scratch"
        host_git("clone", "-q", str(remote), str(scratch), cwd=self.ws)
        head = self.commit(scratch, f"feat: add {name}", name=name)
        host_git("push", "-q", "origin", "main", cwd=scratch)
        return head

    def bare_head(self, remote: Path) -> str:
        return host_git("rev-parse", "refs/heads/main", cwd=remote)

    def notes(self, run: subprocess.CompletedProcess[str]) -> list[str]:
        return [line for line in run.stdout.splitlines() if "unsynced with upstream" in line]

    def test_epc_sync_fetches_upstream_in_a_repo_listing_it(self) -> None:
        self.host.refuse(self.SYNC, 409)
        tip = self.advance(self.upstream, "up.txt")
        self.epc("sync")
        self.assertEqual(host_git("rev-parse", "refs/remotes/upstream/main", cwd=self.primary), tip)

    def test_epc_sync_asks_the_host_to_sync_the_forks_default_branch_with_upstreams_then_fast_forwards_the_primary_checkout(
        self,
    ) -> None:
        tip = self.advance(self.upstream, "up.txt")
        run = self.epc("sync")
        self.assertIn((self.SYNC, {"branch": "main"}), self.host.writes)
        self.assertEqual(self.bare_head(self.origin), tip)
        self.assertEqual(host_git("rev-parse", "HEAD", cwd=self.primary), tip)
        self.assertEqual(self.notes(run), [])

    def test_epc_sync_prints_one_note_where_the_host_refuses_the_forks_sync_and_goes_on_with_its_other_steps_its_exit_status_unchanged(
        self,
    ) -> None:
        self.advance(self.upstream, "up.txt")
        fix = "; sync the fork on its page on GitHub"
        cases = (
            ("refused", lambda: self.host.refuse(self.SYNC, 409), {}, "409 refused"),
            (
                "not installed",
                lambda: self.host.app(installed=[LIB]),
                self.host.app_env(),
                f"the agents' app agents is not installed on {REPO}; install the app at "
                "https://github.com/apps/agents/installations/new",
            ),
        )
        for name, refuse, env, answer in cases:
            with self.subTest(name):
                refuse()
                tip = self.advance(self.origin, f"{name}.txt")
                run = self.epc("sync", env=env)
                self.assertEqual(
                    self.notes(run),
                    [
                        f"epc: the host left main of the fork {REPO} unsynced with upstream: "
                        f"{answer}{fix}"
                    ],
                )
                self.assertEqual(run.stderr, "")
                self.assertEqual(host_git("rev-parse", "HEAD", cwd=self.primary), tip)

    def test_epc_sync_pushes_nothing_to_the_forks_default_branch(self) -> None:
        self.host.refuse(self.SYNC, 409)
        before = self.bare_head(self.origin)
        self.advance(self.upstream, "up.txt")
        folder, log = Path(tempfile.mkdtemp(dir=self.ws)), self.ws / "git-arguments.log"
        (folder / "git").write_text(
            f'#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg"; done >>"{log}"\n'
            f'exec {shutil.which("git")} "$@"\n'
        )
        (folder / "git").chmod(0o755)
        self.epc("sync", env={"PATH": f"{folder}{os.pathsep}{HOST_ENV['PATH']}"})
        self.assertIn("fetch", log.read_text().splitlines())
        self.assertNotIn("push", log.read_text().splitlines())
        self.assertEqual(self.bare_head(self.origin), before)

    def test_epc_sync_asks_no_sync_in_a_repo_listing_no_upstream(self) -> None:
        data = json.loads((self.ws / "epicycle.json").read_text())
        del data["repos"]["repo"]["remotes"]["upstream"]
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        run = self.epc("sync")
        self.assertEqual(
            [path for path, _ in self.host.writes if path.endswith("/merge-upstream")], []
        )
        self.assertEqual(self.notes(run), [])


class TaskRemoveLineTest(HostCase):
    ISSUE = f"/repos/{REPO}/issues/18"
    STARTED = "## Tasks\n\n- [ ] `#18.1` First: In progress"

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.folder = self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo"

    def test_epc_worktree_remove_of_an_unfinished_task_sets_its_line_back_to_planned(self) -> None:
        self.host.app(installed=True)
        app = self.host.app_env()
        self.epc("worktree", "add", "feat/x", env=app)
        self.epc("task", "start", "repo#18.1", env=app)
        self.assertTrue(self.body(self.ISSUE).endswith(self.STARTED), self.body(self.ISSUE))
        run = self.epc("worktree", "remove", "repo#18.1", env=app)
        self.assertIn(f"{REPO}#18 task repo#18.1: Planned\n", run.stdout)
        self.assertTrue(
            self.body(self.ISSUE).endswith("- [ ] `#18.1` First: Planned"), self.body(self.ISSUE)
        )
        self.assertFalse(self.folder.exists())
        self.epc("task", "start", "repo#18.1", env=app)
        self.assertEqual(
            host_git("branch", "--show-current", cwd=self.folder), "task/feat/x/repo-18.1"
        )

    def test_epc_worktree_remove_of_a_task_warns_where_its_line_goes_unwritten_naming_the_fix_and_removes_its_folder(
        self,
    ) -> None:
        self.epc("task", "start", "repo#18.1")
        self.host.refuse(self.ISSUE, 500)
        run = self.epc("worktree", "remove", "repo#18.1")
        self.assertRegex(
            run.stdout,
            rf"(?m)^epc: {REPO}#18: task repo#18\.1's line went unwritten: .*; its line stays "
            r"as it is, so run `epc task start repo#18\.1 --take` again$",
        )
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.body(self.ISSUE), self.STARTED)

    def test_epc_worktree_remove_of_a_finished_task_keeps_its_line_checked(self) -> None:
        self.epc("task", "start", "repo#18.1")
        feature = self.ws / "feat/x" / "repo"
        self.commit(feature, "feat: first\n\nTask: #18.1")
        checked = (
            f"## Tasks\n\n- [x] `#18.1` First: {host_git('rev-parse', 'HEAD', cwd=feature)[:12]}"
        )
        self.feature_issue(body=checked)
        run = self.epc("worktree", "remove", "repo#18.1")
        self.assertNotIn("Planned", run.stdout)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.body(self.ISSUE), checked)

    def test_epc_worktree_remove_of_a_finished_task_whose_line_went_unwritten_keeps_it_in_progress(
        self,
    ) -> None:
        self.epc("task", "start", "repo#18.1")
        self.commit(self.ws / "feat/x" / "repo", "feat: first\n\nTask: #18.1")
        run = self.epc("worktree", "remove", "repo#18.1")
        self.assertNotIn("Planned", run.stdout)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.body(self.ISSUE), self.STARTED)

    def test_epc_worktree_remove_of_a_task_of_a_feature_another_bot_takes_prints_the_owner_refusal_alone(
        self,
    ) -> None:
        self.epc("task", "start", "repo#18.1")
        owned = f"- Owner: `other[bot]`\n\n{self.STARTED}"
        self.host.app(installed=True)
        self.host.between(
            self.ISSUE, lambda: self.host.edit(REPO, 18, editor="other[bot]", body=owned)
        )
        run = self.epc("worktree", "remove", "repo#18.1", env=self.host.app_env())
        self.assertIn(
            "epc: feat/x is owned by other[bot], its feature issue's Owner line says; leave the branch, or at "
            "the user's word run `epc worktree add feat/x --take`\n",
            run.stdout,
        )
        self.assertNotIn("went unwritten", run.stdout)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.body(self.ISSUE), owned)

    def test_epc_worktree_remove_of_a_task_of_a_feature_another_bot_owns_keeps_its_line_saying_so(
        self,
    ) -> None:
        self.epc("task", "start", "repo#18.1")
        owned = f"- Owner: `other[bot]`\n\n{self.STARTED}"
        self.feature_issue(body=owned)
        self.host.app(installed=True)
        run = self.epc("worktree", "remove", "repo#18.1", env=self.host.app_env())
        self.assertIn(
            f"epc: {REPO}#18: task repo#18.1's line stays as it is: other[bot] owns feat/x\n",
            run.stdout,
        )
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.body(self.ISSUE), owned)


class TaskFinishWorktreeTest(WorktreeTestCase):
    def finish(
        self, *args: str, cwd: Path | None = None, ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = self.epc("task", "finish", *args, cwd=cwd or self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def message(self, rev: str, cwd: Path) -> str:
        return git("log", "-1", "--format=%B", rev, cwd=cwd)

    def lines_task(self, blank: int | None = None) -> tuple[Path, Path, Path]:
        ws, feature = self.feature()
        (feature / "lines.txt").write_text(
            "".join("\n" if n == blank else f"line {n}\n" for n in range(1, 11))
        )
        git("add", "-A", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: add lines", cwd=feature)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        return ws, feature, ws / ".tasks" / "feat/x" / "app-1.1" / "app"

    def edit(self, checkout: Path, line: int, text: str, amend: bool = False) -> None:
        lines = (checkout / "lines.txt").read_text().splitlines()
        lines[line - 1] = text
        (checkout / "lines.txt").write_text("\n".join(lines) + "\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qa",
            *(["--amend"] if amend else []),
            "-m",
            f"feat: set line {line}",
            cwd=checkout,
        )

    def unchanged(self, ws: Path, task: str, checkout: Path, head: str, stderr: str) -> None:
        self.assertEqual(self.head("feat/x", ws / "main" / "app"), head)
        self.assertEqual(
            git("branch", "--show-current", cwd=checkout), f"task/feat/x/{task.replace('#', '-')}"
        )
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        self.assertIn(
            f"merge feat/x into task/feat/x/{task.replace('#', '-')} in {checkout}, fix the failure there, then run "
            f"`epc task finish {task} feat/x -m <message>` again",
            stderr,
        )

    def test_epc_task_finish_adds_a_task_as_one_pushed_commit_and_removes_the_task(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.commit(checkout, "more.txt")
        head = self.head("HEAD", feature)
        primary = ws / "main" / "app"
        self.assertEqual(self.branch_config("branch.feat/x.remote", primary), "")
        self.finish("app#1.1", "-m", "feat: land the work", cwd=checkout)
        with self.subTest("one commit on the feature branch with its Task trailer"):
            self.assertEqual(self.head("HEAD~", feature), head)
            self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
            self.assertEqual(
                git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature).splitlines(),
                ["more.txt", "work.txt"],
            )
            self.assertEqual(git("status", "--porcelain", cwd=feature), "")
        with self.subTest("the branch is pushed and the task worktree and its branch are removed"):
            self.assertEqual(
                git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
            )
            self.assertEqual(self.log.read_text().splitlines(), [f"teardown {checkout}"])
            self.assertFalse((ws / ".tasks").exists())
            self.assertEqual(self.branches(ws), ["feat/x", "main"])
        with self.subTest("the feature branch's upstream is origin's branch"):
            self.assertEqual(self.branch_config("branch.feat/x.remote", primary), "origin")
            self.assertEqual(
                self.branch_config("branch.feat/x.merge", primary), "refs/heads/feat/x"
            )
            self.assertEqual(
                git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=primary), "origin/feat/x"
            )
            self.assertEqual(self.head("origin/feat/x", primary), self.head("feat/x", primary))

    def refused_for_a_term(
        self, ws: Path, feature: Path, checkout: Path, name: str, waiting: bool = False
    ) -> None:
        """Refuses a term in a file, then in the message, following each fix to a finish."""
        self.private_terms(ws, "acme")
        self.commit(checkout, "AcmeClient.txt")
        head, work = self.head("HEAD", feature), self.head("HEAD", checkout)

        def refused(message: str, place: str) -> None:
            stderr = self.finish(f"{name}#1.1", "feat/x", "-m", message, ok=False).stderr
            self.assertIn(place, stderr)
            self.assertIn("'acme'", stderr)
            self.assertIn(f"files in {checkout} and commit there, or out of the -m message", stderr)
            self.assertIn(f"epc task finish {name}#1.1", stderr)
            self.assertEqual(self.head("feat/x", ws / "main" / name), head)

        refused("feat: work", "the file name 'AcmeClient.txt' in ")
        self.assertEqual(self.head("HEAD", checkout), work)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        (checkout / "AcmeClient.txt").unlink()
        self.commit(checkout, "client.txt")
        refused("feat: work for Acme", "the message of ")
        result = self.finish(f"{name}#1.1", "feat/x", "-m", "feat: work", ok=not waiting)
        self.assertNotIn("private term", result.stderr)
        self.assertNotEqual(self.head("feat/x", ws / "main" / name), head)

    def test_epc_task_finish_refuses_a_private_term_and_passes_once_each_fix_is_followed(
        self,
    ) -> None:
        self.held_then_refused(*self.task())

    def held_then_refused(
        self, ws: Path, feature: Path, checkout: Path, waiting: bool = False
    ) -> None:
        """Refuses a term the feature holds already, then, rewritten, the task's own."""
        self.private_terms(ws, "acme")
        self.commit(feature, "acme.txt")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: work", ok=False).stderr
        self.assertIn("ask the user to rewrite that commit", stderr)
        self.assertNotIn(str(checkout), stderr)
        self.rewritten(feature)
        self.refused_for_a_term(ws, feature, checkout, "app", waiting)

    def test_epc_task_finish_refuses_a_private_term_in_a_repo_without_epicycle_json(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task()
        self.refused_for_a_term(ws, feature, checkout, "plain")
        with self.subTest("a finish run again pushes no term committed on the feature since"):
            self.commit(feature, "acme.txt")
            held = git("rev-parse", "feat/x", cwd=self.dir / "plain.git")
            stderr = self.finish("plain#1.1", "feat/x", ok=False).stderr
            self.assertIn("the file name 'acme.txt' in ", stderr)
            self.assertIn("ask the user to rewrite that commit", stderr)
            self.assertEqual(git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), held)
            self.rewritten(feature)
            self.finish("plain#1.1", "feat/x")
            self.assertEqual(
                git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), self.head("HEAD", feature)
            )

    def test_epc_task_finish_refuses_a_private_term_where_the_push_waits_for_a_writer(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.waiting_writer(ws)
        self.held_then_refused(ws, feature, checkout, waiting=True)

    def test_without_origin_epc_task_finish_passes_a_term_the_feature_holds_and_refuses_a_new_one(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        git("remote", "remove", "origin", cwd=ws / "main" / "app")
        self.commit(feature, "acme.txt")
        self.refused_for_a_term(ws, feature, checkout, "app")

    def kept(self, ws: Path, feature: Path, checkout: Path, head: str) -> None:
        self.assertEqual(self.head("feat/x", ws / "main" / "app"), head)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")
        self.assertIn("task/feat/x/app-1.1", self.branches(ws))

    def test_epc_task_finish_fast_forwards_a_feature_branch_behind_origin_and_commits_onto_origins_head(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        moved = self.advance()
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertIn(
            f"git -C {feature} merge -q --ff-only --no-overwrite-ignore refs/remotes/origin/feat/x",
            out,
        )
        self.assertEqual(self.head("HEAD~", feature), moved)
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )
        self.assertEqual(git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature), "work.txt")

    def test_epc_task_finish_pushes_the_task_commit_before_the_local_feature_branch_moves(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        head, seen = self.head("HEAD", feature), self.dir / "seen"
        hook = self.dir / "app.git" / "hooks" / "pre-receive"
        hook.write_text(
            f'#!/bin/sh\nenv -i PATH="$PATH" git -C "{ws / "main" / "app"}" rev-parse refs/heads/feat/x '
            f'>"{seen}"\n'
        )
        hook.chmod(0o755)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(seen.read_text().strip(), head)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )

    def test_epc_task_finish_rebuilds_once_onto_origins_head_where_origins_feature_branch_moves_during_the_build_the_kits_pre_push_hook_refusing_the_first_push(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.checking(checkout, self.mover(1))
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertIn("epc: origin/feat/x moved: ", out)
        self.assertIn(
            "pre-push: refusing a non-fast-forward update of refs/heads/feat/x on origin", out
        )
        self.assertIn("; building the task again onto its new head\n", out)
        self.assertEqual(self.message("HEAD~", feature).strip(), "feat: move 0")
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_finish_fails_where_origins_feature_branch_moves_again_after_the_rebuild_keeping_the_task_worktree_its_branch_and_the_feature_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.checking(checkout, self.mover(2))
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("epc task finish: origin/feat/x moved again after the rebuild: ", stderr)
        self.assertIn("; feat/x stays at ", stderr)
        self.assertIn("run `epc task finish app#1.1 feat/x -m <message>` again", stderr)
        self.assertEqual(self.message("feat/x", feature).strip(), "feat: move 0")
        self.kept(ws, feature, checkout, self.head("feat/x", feature))
        self.assertEqual(
            git("log", "-1", "--format=%s", "feat/x", cwd=self.dir / "app.git"), "feat: move 1"
        )

    def test_epc_task_finish_keeps_the_task_worktree_its_branch_and_the_feature_branch_where_origin_refuses_the_push_naming_the_fix_in_one_line(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        head = self.head("HEAD", feature)
        self.deny_pushes(self.dir / "app.git")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("the remote refuses every push", stderr)
        self.assertIn(
            "feat/x and the task stay as they were: once origin takes the push, run "
            "`epc task finish app#1.1 feat/x -m <message>` again",
            stderr,
        )
        self.kept(ws, feature, checkout, head)

    def test_epc_task_finish_with_the_feature_branch_ahead_of_origins_names_the_fix_of_a_refused_push_without_a_rebuild(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.commit(feature, "local.txt")
        head = self.head("HEAD", feature)
        self.deny_pushes(self.dir / "app.git")
        result = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        self.assertNotIn("building the task again", result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(
            "feat/x and the task stay as they were: once origin takes the push, run "
            "`epc task finish app#1.1 feat/x -m <message>` again",
            result.stderr,
        )
        self.kept(ws, feature, checkout, head)

    def test_epc_task_finish_whose_feature_worktree_blocks_the_fast_forward_after_the_push_names_the_cause_and_finishes_on_its_rerun(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        once = self.dir / "once"
        self.checking(checkout, f"[ -e {once} ] || {{ touch {once}; echo x >{feature}/work.txt; }}")
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn(
            f"; origin/feat/x holds the commit {commit[:12]}, and feat/x stays behind origin/feat/x: the user "
            f"clears what blocks the fast-forward in {feature}, then run `epc task finish app#1.1 feat/x`\n",
            stderr,
        )
        self.assertNotIn("diverged", stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        (feature / "work.txt").unlink()
        self.finish("app#1.1", "feat/x")
        self.assertEqual(self.head("HEAD", feature), commit)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_task_finish_stopping_past_its_push_keeps_the_worktree_at_the_commit_and_finishes_on_rerun(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        away = feature.parent / "app.away"
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\nmv "{feature}" "{away}"\n')
        hook.chmod(0o755)
        result = self.epc(
            "task", "finish", "app#1.1", "feat/x", "-m", "feat: land the work", cwd=ws, check=False
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        self.assertEqual(self.head("HEAD", checkout), commit)
        hook.unlink()
        away.rename(feature)
        self.finish("app#1.1", "feat/x")
        self.assertEqual(self.head("HEAD", feature), commit)
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_task_finish_finds_its_commit_on_origin_by_its_change_with_the_worktree_back_on_its_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        primary, head = ws / "main" / "app", self.head("HEAD", feature)
        away = feature.parent / "app.away"
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\nmv "{feature}" "{away}"\n')
        hook.chmod(0o755)
        self.epc(
            "task", "finish", "app#1.1", "feat/x", "-m", "feat: land the work", cwd=ws, check=False
        )
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        hook.unlink()
        away.rename(feature)
        git("switch", "-q", "task/feat/x/app-1.1", cwd=checkout)
        git("update-ref", "-d", "refs/remotes/origin/feat/x", cwd=primary)
        self.assertEqual(self.head("feat/x", primary), head)
        out = self.finish("app#1.1", "feat/x").stdout
        self.assertIn(f"epc: task app#1.1 is on feat/x as {commit[:12]} already", out)
        self.assertEqual(self.head("HEAD", feature), commit)
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_task_finish_leaves_another_workspaces_commit_of_its_task_on_origin_and_adds_its_own(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        clone = self.scratch()
        git("checkout", "-q", "feat/x", cwd=clone)
        (clone / "other.txt").write_text("other\n")
        git("add", "-A", cwd=clone)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "feat: land elsewhere",
            "-m",
            "Task: #1.1",
            cwd=clone,
        )
        git("push", "-q", "origin", "feat/x", cwd=clone)
        theirs = self.head("HEAD", clone)
        git("fetch", "-q", "origin", cwd=ws / "main" / "app")
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertNotIn("already", out)
        self.assertEqual(self.head("HEAD~", feature), theirs)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )

    def test_epc_task_finish_refuses_a_feature_branch_diverged_from_origins_naming_the_commits_origin_lacks_and_the_fix_and_keeps_the_task_worktree_and_its_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        self.commit(feature, "local.txt")
        local = self.head("HEAD", feature)
        self.advance()
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn(
            f"feat/x and origin/feat/x diverged: feat/x holds {local[:12]}, which origin's lacks; the user "
            f"runs `git -C {ws / 'main' / 'app'} branch feat/x-local feat/x` to keep them, then "
            f"`git -C {feature} reset --keep origin/feat/x` to move feat/x back; their change comes back "
            "through a task",
            stderr,
        )
        self.kept(ws, feature, checkout, local)

    def test_epc_task_finish_commits_in_a_repo_without_origin_and_pushes_nothing(self) -> None:
        ws, feature, checkout = self.task()
        git("remote", "remove", "origin", cwd=ws / "main" / "app")
        head = self.head("HEAD", feature)
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertNotIn(" push ", out)
        self.assertEqual(git("branch", "--list", cwd=self.dir / "app.git"), "* main")
        self.assertFalse((ws / ".tasks").exists())

    def test_a_finish_in_a_session_without_the_app_pushes_a_repo_off_github_as_configured(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.env["EPICYCLE_AGENT"] = "1"
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )

    def commands(self, stderr: str, **values: str) -> list[str]:
        """The commands stderr names, each `<name>` as values gives it."""
        found = re.findall("`([^`]+)`", stderr)
        for name, value in values.items():
            found = [command.replace(f"<{name}>", value) for command in found]
        return found

    def test_work_made_after_the_tasks_commit_reaches_a_new_task_by_the_commands_named(
        self,
    ) -> None:
        commit = "git -c core.hooksPath=/dev/null commit -q"
        add = "echo late >late.txt; git add late.txt; "
        late = f"{add}{commit} -m late"
        side = f"git switch -q -c side HEAD~; {late}; git switch -q -; git merge -q --no-edit side"
        for name, task, moves in (
            ("a commit", "app#1.1", late),
            ("a commit of a patch", "app#0.1", late),
            ("an amended commit", "app#1.1", f"{add}{commit} --amend --no-edit"),
            ("a merge", "app#1.1", side),
            ("an undo", "app#1.1", f"git rm -q work.txt; {commit} -m late"),
            ("a conflict", "app#1.1", f"echo late >>work.txt; {commit} -am late"),
        ):
            with self.subTest(name):
                self.setUp()
                ws, feature, checkout = self.task(task)
                branch, later = f"task/feat/x/{task.replace('#', '-')}", self.dir / "later"
                self.checking(checkout, f"git update-ref refs/heads/{branch} $(cat {later})")
                built = self.head("HEAD", checkout)
                run("sh", "-ec", moves, cwd=checkout, env=self.env)
                moved = self.head("HEAD", checkout)
                later.write_text(moved)
                git("reset", "-q", "--hard", built, cwd=checkout)
                stderr = self.finish(task, "feat/x", "-m", "feat: land the work", ok=False).stderr
                self.assertEqual(self.head(branch, checkout), moved)
                self.assertEqual(self.finish(task, "feat/x", ok=False).stderr, stderr)
                *starts, show, merge, last = self.commands(stderr, branch="feat/y", k="2")
                for command in starts:
                    self.epc(*shlex.split(command)[1:], cwd=ws)
                patch = task == "app#0.1"
                new = ws / ".tasks" / ("feat/y/app-0.1" if patch else "feat/x/app-1.2") / "app"
                shown = run("sh", "-c", show, cwd=new, env=self.env).stdout
                self.assertIn(
                    "work.txt" if name in ("an undo", "a conflict") else "late.txt", shown
                )
                merged = run("sh", "-c", merge, cwd=new, env=self.env, check=False)
                self.assertEqual(merged.returncode, int(name == "a conflict"), merged.stderr)
                if name == "a conflict":
                    (new / "work.txt").write_text("resolved\n")
                    hookless = ("-c", "core.hooksPath=/dev/null")
                    git(*hookless, "commit", "-qam", "chore: take the late work", cwd=new)
                elif name != "an undo":
                    self.assertTrue((new / "late.txt").exists())
                self.epc(*shlex.split(last)[1:], cwd=ws)
                self.assertFalse(checkout.parent.exists())
                self.assertNotIn(branch, self.branches(ws))
                self.assertTrue(new.exists())

    def test_a_commit_made_during_the_removal_goes_only_once_another_branch_holds_it(self) -> None:
        ws, feature, checkout = self.task()
        hookless = "git -c core.hooksPath=/dev/null"
        self.env["KIT_TEST_TEARDOWN"] = (
            f"echo late >late.txt; git add late.txt; {hookless} commit -qm late"
        )
        first = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        del self.env["KIT_TEST_TEARDOWN"]
        late = self.head("HEAD", checkout)
        rerun = shlex.split(self.commands(first)[-1])[1:]
        stderr = self.epc(*rerun, cwd=ws, check=False).stderr
        self.assertIn(late[:12], stderr)
        self.assertEqual(self.head("HEAD", checkout), late)
        removal = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertEqual(self.commands(removal), self.commands(stderr))
        # The task branch takes the feature and the commit.
        git("switch", "-q", "task/feat/x/app-1.1", cwd=checkout)
        for command in (("merge", "-q", "feat/x"), ("cherry-pick", late)):
            git("-c", "core.hooksPath=/dev/null", *command, cwd=checkout)
        start, _, merge, last = self.commands(self.finish(*rerun[2:], ok=False).stderr, k="2")
        self.epc(*shlex.split(start)[1:], cwd=ws)
        run("sh", "-c", merge, cwd=ws / ".tasks/feat/x/app-1.2/app", env=self.env)
        self.finish("app#1.2", "feat/x", "-m", "feat: land the late work")
        self.commit(checkout, "later.txt")
        self.assertIn(
            self.head("HEAD", checkout)[:12], self.epc(*rerun, cwd=ws, check=False).stderr
        )
        git("reset", "-q", "--hard", "HEAD~", cwd=checkout)
        self.epc(*shlex.split(last)[1:], cwd=ws)
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual((feature / "late.txt").read_text(), "late\n")

    def test_a_task_commit_of_another_clone_leaves_the_work_a_failed_push_kept(self) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        tip = self.head("HEAD", checkout)
        hook = self.dir / "app.git" / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        self.finish(*args, ok=False)
        hook.unlink()
        clone = self.scratch()
        git("checkout", "-q", "feat/x", cwd=clone)
        (clone / "else.txt").write_text("else\n")
        git("add", "-A", cwd=clone)
        git("commit", "-qm", "feat: land elsewhere", "-m", "Task: #1.1", cwd=clone)
        git("push", "-q", "origin", "feat/x", cwd=clone)
        git("pull", "-q", "--ff-only", "origin", "feat/x", cwd=feature)
        for stderr in (
            self.finish(*args, ok=False).stderr,
            self.refused("app#1.1", cwd=ws, action="remove"),
        ):
            self.assertIn(f"git merge {tip[:12]}", stderr)
            self.assertEqual(self.head("task/feat/x/app-1.1", checkout), tip)
            self.assertTrue((checkout / "work.txt").exists())

    def stopped_at_teardown(self, task: str = "app#1.1", readme: str = "") -> tuple[Path, Path]:
        """(workspace, checkout) once the finish of task landed its commit and kept its worktree,
        on its branch.
        readme: what the task writes to README.md, where given."""
        ws, _, checkout = self.task(task)
        if readme:
            (checkout / "README.md").write_text(readme)
            self.late(checkout)
        self.env["KIT_TEST_TEARDOWN"] = "exit 1"
        self.finish(task, "feat/x", "-m", "feat: land the work", ok=False)
        del self.env["KIT_TEST_TEARDOWN"]
        git("switch", "-q", f"task/feat/x/{checkout.parent.name}", cwd=checkout)
        return ws, checkout

    def late(self, checkout: Path) -> str:
        git("add", "-A", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "fix: late", cwd=checkout)
        return self.head("HEAD", checkout)

    def test_late_work_that_only_moves_or_indents_a_line_is_named_without_a_record(self) -> None:
        for name, before, after in (
            ("a dedent", "if a:\n    b()\n    c()\n", "if a:\n    b()\nc()\n"),
            ("a moved line", "added\n# app\n", "# app\nadded\n"),
        ):
            with self.subTest(name):
                self.setUp()
                ws, checkout = self.stopped_at_teardown(readme=before)
                record = f"branch.task/feat/x/app-1.1.{worktree.BUILT_KEY}"
                git("config", "--unset", record, cwd=checkout)
                (checkout / "README.md").write_text(after)
                late = self.late(checkout)
                for stderr in (
                    self.finish("app#1.1", "feat/x", ok=False).stderr,
                    self.refused("app#1.1", cwd=ws, action="remove"),
                ):
                    self.assertIn(f"git merge {late[:12]}", stderr)
                self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)
                git("reset", "-q", "--hard", "HEAD~", cwd=checkout)
                self.finish("app#1.1", "feat/x")
                self.assertFalse(checkout.parent.exists())

    def test_late_work_a_merge_driver_would_leave_out_is_named(self) -> None:
        ws, checkout = self.stopped_at_teardown()
        feature = ws / "feat/x" / "app"
        info = ws / "main" / "app" / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("README.md merge=union\n")
        (feature / "README.md").write_text("# changed\n")
        self.late(feature)
        (checkout / "README.md").write_text("")
        late = self.late(checkout)
        self.assertIn(f"git merge {late[:12]}", self.finish("app#1.1", "feat/x", ok=False).stderr)
        self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)

    def test_a_late_undo_on_a_patchs_branch_stays_through_epc_worktree_remove(self) -> None:
        ws, checkout = self.stopped_at_teardown("app#0.1")
        (checkout / "work.txt").unlink()
        late = self.late(checkout)
        git("checkout", "-q", "--detach", "feat/x", cwd=checkout)
        for args in (("app#0.1", "feat/x"), ("app#0.1",)):
            stderr = self.refused(*args, cwd=ws, action="remove")
            self.assertIn(f"git merge {late[:12]}", stderr)
        self.assertEqual(self.head("task/feat/x/app-0.1", checkout), late)

    def test_epc_sync_keeps_a_late_undo_on_the_task_branch_of_a_merged_feature(self) -> None:
        ws, checkout = self.stopped_at_teardown()
        clone = self.scratch()
        git("merge", "-q", "--no-ff", "--no-edit", "origin/feat/x", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        (checkout / "work.txt").unlink()
        late = self.late(checkout)
        git("checkout", "-q", "--detach", "feat/x", cwd=checkout)
        self.assertIn(f"git merge {late[:12]}", self.epc("sync", cwd=ws).stdout)
        self.assertEqual(self.head("task/feat/x/app-1.1", checkout), late)

    def test_an_undo_made_during_the_removal_stays_beside_an_open_task(self) -> None:
        for undone in ("work.txt", "other.txt"):
            with self.subTest(undone):
                self.setUp()
                ws, feature, checkout = self.task()
                self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
                # The feature gains a file that the task's branch lacks.
                self.commit(feature, "other.txt")
                undo = f"git rm -q {undone}; git -c core.hooksPath=/dev/null commit -qm undo"
                self.env["KIT_TEST_TEARDOWN"] = undo
                self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
                del self.env["KIT_TEST_TEARDOWN"]
                late = self.head("HEAD", checkout)
                stderr = self.finish("app#1.1", "feat/x", ok=False).stderr
                self.assertIn(f"git merge {late[:12]}", stderr)
                self.assertEqual(self.head("HEAD", checkout), late)

    def test_epc_worktree_remove_keeps_a_task_whose_commit_origin_alone_holds(self) -> None:
        ws, feature, checkout = self.task()
        (self.dir / "mine.txt").write_text("mine\n")
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text(f'#!/bin/sh\nmv "{self.dir / "mine.txt"}" "{feature / "work.txt"}"\n')
        hook.chmod(0o755)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        hook.unlink()
        stderr = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertTrue(checkout.is_dir())
        (feature / "work.txt").unlink()
        self.epc(*shlex.split(self.commands(stderr)[-1])[1:], cwd=ws)
        self.assertTrue((feature / "work.txt").exists())
        self.assertFalse(checkout.exists())

    def test_a_rerun_knows_the_pushed_commit_whose_files_the_commit_hook_changed(self) -> None:
        ws, feature, checkout = self.task()
        strip = (
            "sed 's/ *$//' code.py >code.tmp && mv code.tmp code.py && "
            'GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git add code.py'
        )
        self.checking(checkout, {"commit": strip, "feature": "true"})
        (checkout / "code.py").write_text("x = 1   \n")
        (checkout / "local.log").write_text("task\n")
        git("add", "-f", "code.py", "local.log", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: add code", cwd=checkout)
        (feature / "local.log").write_text("mine\n")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        (feature / "local.log").unlink()
        self.epc(*shlex.split(self.commands(stderr)[-1])[1:], cwd=ws)
        self.assertEqual((feature / "code.py").read_text(), "x = 1\n")
        self.assertFalse(checkout.parent.exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_a_fast_forward_keeps_an_ignored_file_of_the_feature_worktree(self) -> None:
        ws, feature, checkout = self.task()
        (checkout / "local.log").write_text("task\n")
        git("add", "-f", "local.log", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: add it", cwd=checkout)
        (feature / "local.log").write_text("mine\n")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("local.log", stderr)
        self.assertEqual((feature / "local.log").read_text(), "mine\n")
        # A rerun and a merge move the feature to origin's head.
        for command in (("task", "finish", "app#1.1", "feat/x"), ("worktree", "merge", "feat/x")):
            with self.subTest(command=command):
                self.assertIn("local.log", self.epc(*command, cwd=ws, check=False).stderr)
                self.assertEqual((feature / "local.log").read_text(), "mine\n")
        (feature / "local.log").unlink()
        self.epc(*shlex.split(self.commands(stderr)[-1])[1:], cwd=ws)
        self.assertEqual((feature / "local.log").read_text(), "task\n")
        self.assertFalse(checkout.exists())

    def test_a_fast_forward_an_ignored_file_blocks_moves_no_feature_without_origin(self) -> None:
        ws, feature, checkout = self.task()
        git("remote", "remove", "origin", cwd=ws / "main" / "app")
        (checkout / "local.log").write_text("task\n")
        git("add", "-f", "local.log", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: add it", cwd=checkout)
        (feature / "local.log").write_text("mine\n")
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("local.log", stderr)
        self.assertNotIn("moved", stderr)
        self.assertEqual((feature / "local.log").read_text(), "mine\n")
        self.kept(ws, feature, checkout, head)

    def test_a_merge_of_the_base_keeps_an_ignored_file_of_the_feature_worktree(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.push_commit("app", path="local.txt")
        (ws / "main" / "app" / ".git" / "info" / "exclude").write_text("local.txt\n")
        (feature / "local.txt").write_text("mine\n")
        stderr = self.refused("feat/x", cwd=ws, action="merge")
        self.assertIn("local.txt", stderr)
        self.assertEqual((feature / "local.txt").read_text(), "mine\n")

    def test_a_check_that_leaves_many_files_names_the_first_and_the_count(self) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, "for n in $(seq 100 199); do echo >made$n.txt; done")
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("made100.txt", stderr)
        self.assertIn("92 more", stderr)
        self.assertNotIn("made199.txt", stderr)

    def test_epc_task_finish_removes_the_task_folders_locked_peers(self) -> None:
        self.workspace("app", "lib")
        ws, feature = self.feature("feat/x", "--repo", "app")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        peer = ws / ".tasks" / "feat/x" / "app-1.1" / "lib"
        self.assertTrue(peer.is_dir())
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertFalse((ws / ".tasks").exists())
        self.assertNotIn(str(peer), git("worktree", "list", "--porcelain", cwd=ws / "main" / "lib"))

    @staticmethod
    def built(out: list[str]) -> str:
        """The commit the first switch a finish prints goes to."""
        return next(line for line in out if " switch " in line).split()[-1]

    def test_epc_task_finish_prints_each_git_command_that_changes_a_ref_the_index_or_a_worktree(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        tip = self.head("HEAD", checkout)
        out = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stdout.splitlines()
        primary, commit = ws / "main" / "app", self.head("HEAD", feature)
        built = self.built(out)
        self.assertEqual(
            [line for line in out if line.startswith("git ")],
            [
                f"git -C {checkout} switch -q --no-overwrite-ignore --no-recurse-submodules --detach {built}",
                f"git -C {checkout} reset -q --soft {self.head('HEAD~', feature)}",
                f"git -C {checkout} commit -q -m 'feat: land the work' -m 'Task: #1.1'",
                f"git -C {feature} push -q origin {commit}:refs/heads/feat/x",
                f"git -C {feature} merge -q --ff-only --no-overwrite-ignore {commit}",
                f"git -C {primary} worktree remove {checkout}",
                f"git -C {primary} update-ref -d refs/heads/task/feat/x/app-1.1 {tip}",
                f"git -C {primary} config --local --remove-section branch.task/feat/x/app-1.1",
            ],
        )
        (feature / "lines.txt").write_text("".join(f"line {n}\n" for n in range(1, 11)))
        git("add", "-A", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: add lines", cwd=feature)
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.2" / "app"
        self.edit(checkout, 5, "task")
        self.edit(feature, 3, "rewritten", amend=True)
        tip = self.head("HEAD", checkout)
        out = self.finish("app#1.2", "feat/x", "-m", "feat: land more work").stdout.splitlines()
        commit, built = self.head("HEAD", feature), self.built(out)
        self.assertEqual(
            [line for line in out if line.startswith("git ")],
            [
                f"git -C {checkout} switch -q --no-overwrite-ignore --no-recurse-submodules --detach {built}",
                f"git -C {checkout} reset -q --soft {self.head('HEAD~', feature)}",
                f"git -C {checkout} commit -q -m 'feat: land more work' -m 'Task: #1.2'",
                f"git -C {feature} push -q origin {commit}:refs/heads/feat/x",
                f"git -C {feature} merge -q --ff-only --no-overwrite-ignore {commit}",
                f"git -C {primary} worktree remove {checkout}",
                f"git -C {primary} update-ref -d refs/heads/task/feat/x/app-1.2 {tip}",
                f"git -C {primary} config --local --remove-section branch.task/feat/x/app-1.2",
            ],
        )

    def test_epc_task_finish_reapplies_a_task_whose_diff_ends_on_a_blank_context_line(self) -> None:
        ws, feature, checkout = self.lines_task(blank=8)
        self.edit(checkout, 5, "task")
        self.edit(feature, 2, "rewritten", amend=True)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        lines = (feature / "lines.txt").read_text().splitlines()
        self.assertEqual((lines[1], lines[4], lines[7]), ("rewritten", "task", ""))
        self.assertFalse((ws / ".tasks").exists())

    def commit_bytes(self, checkout: Path, name: str, data: bytes, amend: bool = False) -> None:
        (checkout / name).write_bytes(data)
        git("add", "-A", cwd=checkout)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-q",
            *(["--amend"] if amend else []),
            "-m",
            f"feat: set {name}",
            cwd=checkout,
        )

    def test_epc_task_finish_reapplies_a_task_changing_a_file_of_crlf_line_ends(self) -> None:
        ws, feature = self.feature()
        lines = [f"line {n}".encode() for n in range(1, 11)]
        self.commit_bytes(feature, "crlf.txt", b"\r\n".join(lines) + b"\r\n")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit_bytes(
            checkout, "crlf.txt", b"\r\n".join(lines[:4] + [b"task"] + lines[5:]) + b"\r\n"
        )
        self.commit_bytes(
            feature,
            "crlf.txt",
            b"\r\n".join(lines[:1] + [b"rewritten"] + lines[2:]) + b"\r\n",
            amend=True,
        )
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(
            (feature / "crlf.txt").read_bytes(),
            b"\r\n".join(lines[:1] + [b"rewritten"] + lines[2:4] + [b"task"] + lines[5:]) + b"\r\n",
        )

    def test_epc_task_finish_commits_a_task_changing_a_file_outside_utf_8(self) -> None:
        ws, feature = self.feature()
        self.commit_bytes(feature, "latin.txt", b"caf\xe9\n")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit_bytes(checkout, "latin.txt", b"caf\xe9 cr\xe8me\n")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual((feature / "latin.txt").read_bytes(), b"caf\xe9 cr\xe8me\n")

    def test_epc_task_finish_takes_any_message_in_a_repo_without_its_own_epicycle_json(
        self,
    ) -> None:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(check="true")
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        self.epc("task", "start", "plain#1.1", "feat/x", cwd=self.ws)
        self.commit(self.ws / ".tasks" / "feat/x" / "plain-1.1" / "plain")
        self.finish("plain#1.1", "feat/x", "-m", "Land the work.")
        self.assertEqual(
            self.message("HEAD", self.ws / "feat/x" / "plain"), "Land the work.\n\nTask: #1.1"
        )

    def test_epc_task_finish_runs_the_workspace_entrys_check_in_a_repo_without_epicycle_json_and_leaves_the_feature_branch_unchanged_when_it_fails(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task(check='pwd -P >>"$KIT_TEST_LOG"; exit 3')
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(
            'the check `pwd -P >>"$KIT_TEST_LOG"; exit 3` failed (exit 3); feat/x stays at', stderr
        )
        self.assertEqual(self.log.read_text().splitlines()[-1], str(checkout))
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/plain-1.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")

    def test_epc_task_finish_in_a_repo_without_a_check_warns_and_commits_the_task(self) -> None:
        ws, feature, checkout = self.plain_task()
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", "feat/x", "-m", "feat: land the work").stderr
        self.assertIn(
            "epc: warning: plain holds no check; declare check.feature in the workspace's entry for "
            "plain\n",
            stderr,
        )
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")

    def test_epc_task_finish_in_a_repo_whose_epicycle_json_holds_no_check_warns_and_commits_the_task(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        data = json.loads((checkout / "epicycle.json").read_text())
        del data["check"]
        (checkout / "epicycle.json").write_text(json.dumps(data))
        git(
            "-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: drop the check", cwd=checkout
        )
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stderr
        self.assertIn(
            "epc: warning: app holds no check; declare check.feature in its epicycle.json\n", stderr
        )
        self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_checkout_holding_check_commit_alone_finishes_with_no_warning_and_passes_the_pr_check(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, {"commit": "true"})
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work").stderr
        self.assertNotIn("warning", stderr)
        out = self.epc("worktree", "check", "feat/x", cwd=ws).stdout
        self.assertIn("check.pr", out)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"),
            self.head("HEAD", feature),
        )

    def test_a_finish_where_check_pr_is_another_command_leaves_the_pr_check_to_run(self) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, {"feature": "true", "pr": 'echo pr >>"$KIT_TEST_LOG"'})
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"), "")
        self.epc("worktree", "check", "feat/x", cwd=ws)
        self.assertIn("pr", self.log.read_text().splitlines())

    def test_a_finish_whose_commit_hook_stages_a_file_records_nothing(self) -> None:
        ws, feature, checkout = self.task()
        stage = 'echo gen >gen.txt && GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git add gen.txt'
        self.checking(checkout, {"commit": stage, "feature": "true"})
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(git("show", "HEAD:gen.txt", cwd=feature), "gen")
        self.assertEqual(self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"), "")

    def test_a_finish_whose_check_the_workspace_entry_names_records_nothing(self) -> None:
        ws, _, _ = self.plain_task(check="true")
        self.finish("plain#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.branch_config("branch.feat/x.epc-checked", ws / "main" / "plain"), "")

    def test_a_finish_whose_check_fails_keeps_the_former_record(self) -> None:
        ws, _, checkout = self.task()
        self.checking(checkout, "false")
        git("config", "branch.feat/x.epc-checked", "1" * 40, cwd=ws / "main" / "app")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", ws / "main" / "app"), "1" * 40
        )

    def test_epc_task_finish_into_a_detached_feature_worktree_names_git_switch(self) -> None:
        ws, feature, checkout = self.task()
        git("switch", "-q", "--detach", cwd=feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(f"the user runs `git -C {feature} switch feat/x`", stderr)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")

    def test_epc_task_finish_reapplies_a_task_onto_a_feature_branch_rebased_under_it(self) -> None:
        ws, feature, checkout = self.lines_task()
        self.edit(checkout, 5, "task")
        self.edit(feature, 3, "rewritten", amend=True)
        head = self.head("HEAD", feature)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature), "lines.txt")
        self.assertEqual(
            (feature / "lines.txt").read_text().splitlines()[2:5], ["rewritten", "line 4", "task"]
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_finish_reapplies_a_task_holding_a_merge_of_its_feature_onto_the_feature_rewritten_under_it(
        self,
    ) -> None:
        ws, feature, checkout = self.lines_task()
        self.commit(checkout)
        self.commit(feature, "g.txt")
        git("-c", "core.hooksPath=/dev/null", "merge", "-q", "--no-edit", "feat/x", cwd=checkout)
        self.commit(checkout, "w2.txt")
        self.edit(feature, 3, "rewritten", amend=True)
        head = self.head("HEAD", feature)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(
            git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature).splitlines(),
            ["w2.txt", "work.txt"],
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_finish_refuses_a_reapplied_task_whose_diff_differs_from_the_tasks(
        self,
    ) -> None:
        ws, feature, checkout = self.lines_task()
        self.edit(checkout, 5, "task")
        self.commit(checkout, "more.txt")
        self.edit(feature, 5, "task", amend=True)
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn(
            "the change task/feat/x/app-1.1 makes on feat/x differs from the task's own", stderr
        )
        self.unchanged(ws, "app#1.1", checkout, head, stderr)

    def test_epc_task_finish_refuses_a_task_whose_fork_point_is_lost_where_the_squash_differs_from_the_task(
        self,
    ) -> None:
        ws, feature, _ = self.lines_task()
        self.epc("worktree", "remove", "app#1.1", cwd=ws)
        self.commit(feature, "feature.txt")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit(checkout)
        self.edit(feature, 3, "rewritten", amend=True)
        git("reflog", "expire", "--expire=now", "--all", cwd=ws / "main" / "app")
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("differs from the task's own", stderr)
        self.unchanged(ws, "app#1.1", checkout, head, stderr)

    def test_epc_task_finish_refuses_a_message_the_commit_message_rules_refuse_before_any_change(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        result = self.finish("app#1.1", "feat/x", "-m", "Land the work.", ok=False)
        self.assertIn(
            "the commit message fails its check: header must be `type(scope): summary`",
            result.stderr,
        )
        self.assertEqual(
            result.stdout,
            "epc: app#1 went unread: the origin of app is on a host epc has no provider "
            "for; the finish of app#1.1 on feat/x goes on unchecked\n",
        )
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")

    def test_epc_task_finish_leaves_the_feature_branch_unchanged_when_the_squash_conflicts(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.commit(checkout, "README.md")
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("README.md", stderr)
        self.unchanged(ws, "app#1.1", checkout, head, stderr)

    def test_work_done_during_the_check_of_a_finish_stands_in_the_task_worktree_and_refuses_it(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        head = self.head("HEAD", feature)
        commit = "git -c core.hooksPath=/dev/null commit -qm 'feat: mine'"
        several = (
            "echo edited >>README.md; echo new >new.txt; "
            f"echo mine >mine.txt; git add mine.txt; {commit} mine.txt"
        )
        cases = (
            (f"{several}; exit 1", {"README.md", "new.txt", "mine.txt"}),
            (several, {"README.md", "new.txt", "mine.txt"}),
            ("echo again >>work.txt; git add work.txt", {"work.txt"}),
        )
        for check, paths in cases:
            with self.subTest(check):
                self.checking(checkout, check)
                task = self.head("HEAD", checkout)
                args = ("app#1.1", "feat/x", "-m", "feat: land the work")
                stderr = self.finish(*args, ok=False).stderr
                self.assertEqual(len(stderr.splitlines()), 1, stderr)
                for path in paths:
                    self.assertIn(path, stderr)
                self.assertEqual(self.head("task/feat/x/app-1.1", checkout), task)
                self.assertEqual(
                    git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1"
                )
                status = git("status", "--porcelain", cwd=checkout).splitlines()
                self.assertEqual({line.split()[-1] for line in status}, paths)
                if "mine.txt" in paths:
                    self.assertEqual((checkout / "README.md").read_text(), "# app\nedited\n")
                    self.assertEqual((checkout / "mine.txt").read_text(), "mine\n")
                    found = git("log", "-g", "--format=%H %s", "HEAD", cwd=checkout).splitlines()
                    mine = next(line.split()[0] for line in found if line.endswith("feat: mine"))
                    self.assertIn(mine[:12], stderr)
                self.assertEqual(self.head("HEAD", feature), head)
                self.assertEqual(self.head("feat/x", self.dir / "app.git"), head)
                git("reset", "-q", "--hard", cwd=checkout)
                git("clean", "-qfd", cwd=checkout)

    def test_a_finish_whose_switch_an_ignored_file_blocks_leaves_the_file_and_the_task_branch(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        (feature / "notes.log").write_text("the feature's\n")
        git("add", "-f", "notes.log", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: notes", cwd=feature)
        (checkout / "notes.log").write_text("mine\n")
        head, task = self.head("HEAD", feature), self.head("HEAD", checkout)
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertIn("notes.log", self.finish(*args, ok=False).stderr)
        self.assertEqual((checkout / "notes.log").read_text(), "mine\n")
        self.assertEqual(self.head("HEAD", checkout), task)
        self.kept(ws, feature, checkout, head)

    def test_the_commands_a_refused_return_prints_bring_the_work_to_the_task_branch(self) -> None:
        ws, feature, checkout = self.lines_task()
        self.commit(checkout)
        once = shlex.quote(str(self.dir / "once"))
        self.checking(checkout, f"mkdir {once} 2>/dev/null && echo mine >>lines.txt; true")
        # The file differs on the feature, so git refuses to carry its edit to the task branch.
        self.edit(feature, 2, "feature")
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        refused = self.finish(*args, ok=False).stderr
        self.assertIn("lines.txt", refused)
        self.assertEqual((checkout / "lines.txt").read_text().splitlines()[-1], "mine")
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: mine", cwd=checkout)
        mine = self.head("HEAD", checkout)
        stderr = self.finish(*args, ok=False).stderr
        commands = re.findall(r"`(git -C [^`]+)`", stderr)
        self.assertIn("cherry-pick", commands[-1])
        self.assertEqual(
            commands,
            [
                command.replace("<commit>", mine[:12])
                for command in re.findall(r"`(git -C [^`]+)`", refused)
            ],
        )
        for command in commands:
            run("sh", "-c", command, cwd=self.ws, env=self.env)
        self.finish(*args)
        lines = (feature / "lines.txt").read_text().splitlines()
        self.assertEqual((lines[1], lines[-1]), ("feature", "mine"))
        self.assertEqual((feature / "work.txt").read_text(), "work.txt\n")

    def test_a_return_an_ignored_file_blocks_prints_a_switch_that_keeps_the_file(self) -> None:
        ws, feature = self.feature()
        self.commit(feature, "out.txt")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit(checkout)
        self.checking(checkout, "echo mine >out.txt; exit 1")
        git("rm", "-q", "out.txt", cwd=feature)
        (feature / ".gitignore").write_text("*.log\nout.txt\n")
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: ignore it", cwd=feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("out.txt", stderr)
        command = re.findall(r"`(git -C [^`]+)`", stderr)[0]
        refused = run("sh", "-c", command, cwd=self.ws, env=self.env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual((checkout / "out.txt").read_text(), "mine\n")
        (checkout / "out.txt").rename(self.dir / "out.txt")
        run("sh", "-c", command, cwd=self.ws, env=self.env)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")

    def test_a_task_beside_a_submodule_its_feature_moved_lands_and_keeps_the_submodules_files(
        self,
    ) -> None:
        local = ("-c", "protocol.file.allow=always")
        quiet = ("-c", "core.hooksPath=/dev/null")
        library = self.dir / "library"
        run("git", "init", "-q", "-b", "main", library, cwd=self.dir)
        self.commit(library, "a.txt")
        old = self.head("HEAD", library)
        ws, feature = self.feature()
        git(*local, "submodule", "--quiet", "add", str(library), "sub", cwd=feature)
        git(*quiet, "commit", "-qm", "feat: add the submodule", cwd=feature)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        git(*local, "submodule", "--quiet", "update", "--init", cwd=checkout)
        self.commit(checkout)
        self.commit(feature / "sub", "b.txt")
        git(*quiet, "commit", "-qam", "feat: move the submodule", cwd=feature)
        new = self.head("HEAD", feature / "sub")
        args = ("app#1.1", "feat/x", "-m", "feat: land the work")
        with self.subTest("a gitlink staged during the check"):
            self.checking(checkout, f"git update-index --cacheinfo 160000,{'1' * 40},sub")
            self.assertIn("sub changed during the check", self.finish(*args, ok=False).stderr)
            git("update-index", "--cacheinfo", f"160000,{new},sub", cwd=checkout)
            git("switch", "-q", "task/feat/x/app-1.1", cwd=checkout)
        self.checking(checkout, "echo edited >>sub/a.txt")
        for key, value in (("submodule.recurse", "true"), ("push.recurseSubmodules", "no")):
            git("config", key, value, cwd=ws / "main" / "app")
        # The removal then keeps the worktree for the edit in its submodule.
        self.assertIn("uncommitted changes", self.finish(*args, ok=False).stderr)
        self.assertEqual(self.message("HEAD", feature), "feat: land the work\n\nTask: #1.1")
        self.assertEqual(self.head("HEAD:sub", feature), new)
        self.assertEqual(self.head("HEAD", checkout / "sub"), old)
        self.assertEqual((checkout / "sub" / "a.txt").read_text(), "a.txt\nedited\n")

    def test_an_index_locked_after_the_check_fails_the_finish_with_gits_message(self) -> None:
        ws, feature, checkout = self.task()
        self.checking(checkout, 'touch "$(git rev-parse --git-path index.lock)"')
        head = self.head("HEAD", feature)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("write-tree", stderr)
        self.assertIn("index.lock", stderr)
        self.assertEqual(self.head("HEAD", feature), head)

    def test_a_hook_that_changes_the_files_or_commits_during_the_finish_refuses_it(self) -> None:
        ws, feature, checkout = self.task()
        head = self.head("HEAD", feature)
        hooks_at = Path(git("rev-parse", "--git-path", "hooks", cwd=ws / "main" / "app"))
        hooks_at = ws / "main" / "app" / hooks_at
        once = f'mkdir "{self.dir / "once"}" 2>/dev/null || exit 0\n'
        commit = "git -c core.hooksPath=/dev/null commit -qm 'feat: mine'"
        for name, script in (
            ("post-checkout", "echo loose >loose.txt\n"),
            ("post-commit", f"{once}echo loose >loose.txt; git add loose.txt; {commit}\n"),
        ):
            with self.subTest(name):
                hook = hooks_at / name
                hook.write_text(f"#!/bin/sh\n{script}")
                hook.chmod(0o755)
                args = ("app#1.1", "feat/x", "-m", "feat: land the work")
                result = self.finish(*args, ok=False)
                hook.unlink()
                self.assertIn("loose.txt", result.stderr)
                self.assertEqual("running the check" in result.stdout, name == "post-commit")
                self.assertEqual((checkout / "loose.txt").read_text(), "loose\n")
                self.assertEqual(
                    git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1"
                )
                self.assertEqual(self.head("HEAD", feature), head)
                self.assertEqual(git("branch", "--list", "feat/x", cwd=self.dir / "app.git"), "")
                git("rm", "-qf", "--cached", "--ignore-unmatch", "loose.txt", cwd=checkout)
                (checkout / "loose.txt").unlink()

    def test_a_refused_push_after_a_commit_hook_staged_a_file_leaves_the_task_worktree_clean(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        stage = 'echo gen >gen.txt && GIT_INDEX_FILE="$EPICYCLE_CHECK_INDEX" git add gen.txt'
        self.checking(checkout, {"commit": stage, "feature": "true"})
        head = self.head("HEAD", feature)
        self.deny_pushes(self.dir / "app.git")
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False)
        self.kept(ws, feature, checkout, head)

    def test_a_file_staged_during_the_first_push_refuses_the_rebuild_and_is_not_pushed(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        self.publish(feature)
        bare = self.dir / "app.git"
        hook = bare / "hooks" / "pre-receive"
        hook.write_text(f"""#!/bin/sh
mkdir "{self.dir / "once"}" 2>/dev/null || exit 0
unset $(git rev-parse --local-env-vars) GIT_QUARANTINE_PATH
echo staged >"{checkout}/staged.txt" && git -C "{checkout}" add staged.txt
{shlex.quote(self.mover(1))}
exit 1
""")
        hook.chmod(0o755)
        stderr = self.finish("app#1.1", "feat/x", "-m", "feat: land the work", ok=False).stderr
        self.assertIn("origin/feat/x moved", stderr)
        self.assertIn("staged.txt", stderr)
        self.assertEqual(self.message("feat/x", bare).strip(), "feat: move 0")
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/app-1.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  staged.txt")

    def test_a_task_and_its_feature_appending_to_a_file_of_the_union_merge_both_land(self) -> None:
        ws, feature = self.feature()
        (feature / ".gitattributes").write_text("log.md merge=union\n")
        self.commit(feature, "log.md")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        for at, line in ((checkout, "task"), (feature, "feature")):
            (at / "log.md").write_text(f"log.md\n{line}\n")
            git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "docs: log", cwd=at)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(
            (feature / "log.md").read_text().splitlines(), ["log.md", "feature", "task"]
        )

    def test_a_finish_whose_push_passes_and_answers_nothing_finishes_the_task(self) -> None:
        ws, feature, checkout = self.task()
        hook = self.dir / "app.git" / "hooks" / "post-receive"
        hook.write_text("#!/bin/sh\nkill -9 $PPID\n")
        hook.chmod(0o755)
        self.finish("app#1.1", "feat/x", "-m", "feat: land the work")
        self.assertEqual(self.head("feat/x", self.dir / "app.git"), self.head("HEAD", feature))
        self.assertFalse((ws / ".tasks").exists())


class MergeTest(WorktreeTestCase):
    def merge(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.epc("worktree", "merge", *args, cwd=self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def moved_main(self, path: str = "more.txt") -> tuple[Path, str, str]:
        """Returns (the feature worktree, its head, main's head)."""
        ws, feature = self.feature()
        self.commit(feature)
        return feature, self.head("HEAD", feature), self.push_commit("app", path=path)

    def conflicted(self, name: str = "app") -> tuple[Path, str, str, Path, str]:
        """Returns (the feature worktree, its head, main's head, the task worktree, the merge's
        stderr)."""
        if name == "app":
            _, feature = self.feature()
        else:
            self.epc("clone", self.remote(name, own_config=False), "--dir", "ws", cwd=self.outside)
            self.epc("worktree", "add", "feat/x", cwd=self.ws)
            feature = self.ws / "feat/x" / name
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head, main = self.head("HEAD", feature), self.push_commit(name, path="README.md")
        stderr = self.merge("feat/x", ok=False).stderr
        return feature, head, main, self.ws / ".tasks" / "feat/x" / "merge" / name, stderr

    def test_epc_sync_names_a_folder_holding_a_merge_under_way(self) -> None:
        self.conflicted()
        out = self.epc("sync", cwd=self.ws).stdout
        self.assertIn(f"epc: kept {self.ws / 'feat/x'}: ", out)

    def message_of(self, rev: str, cwd: Path) -> str:
        return git("log", "-1", "--format=%s", rev, cwd=cwd)

    def assert_merged(self, feature: Path, head: str, base: str, base_name: str = "main") -> None:
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "HEAD", cwd=feature).split()[1:], [head, base]
        )
        self.assertEqual(
            git("log", "-1", "--format=%s", cwd=feature), f"Merge branch '{base_name}' into feat/x"
        )
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"), self.head("HEAD", feature)
        )
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/feat/x/merge", self.branches(self.ws))

    def test_epc_worktree_merge_merges_a_clean_base_and_removes_its_worktree_branch_and_empty_folders(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        out = self.merge("feat/x").stdout
        self.assert_merged(feature, head, main)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertIn(f"setup {checkout}", self.log.read_text().splitlines())
        self.assertIn(f"teardown {checkout}", self.log.read_text().splitlines())
        self.assertIn(
            f"git -C {checkout} -c merge.conflictStyle=zdiff3 merge -q --no-ff --no-commit", out
        )

    def test_epc_worktree_merge_stops_on_a_conflict_naming_the_files_and_continue_takes_the_resolution(
        self,
    ) -> None:
        feature, head, main, checkout, stderr = self.conflicted()
        self.assertIn(
            "merging main into feat/x conflicts in README.md; resolve the conflicts, then commit it in "
            f"{checkout}, then run `epc worktree merge --continue feat/x`; to drop the merge, run `epc worktree merge --abort "
            "feat/x`\n",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        conflict = (checkout / "README.md").read_text().split("|||||||", 1)
        with self.subTest("the conflict shows the base's lines"):
            self.assertEqual(len(conflict), 2, conflict)
            base = git("show", f"{main}~:README.md", cwd=checkout)
            self.assertIn(base, conflict[1].split("=======")[0])
        self.assertIn(
            f"{checkout} holds a merge under way; resolve the merge, then run `git -C {checkout} commit --no-edit`",
            self.merge("--continue", "feat/x", ok=False).stderr,
        )
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        self.merge("--continue", "feat/x")
        self.assert_merged(feature, head, main)
        self.assertEqual((feature / "README.md").read_text(), "both\n")
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", self.ws / "main" / "app"),
            self.head("HEAD", feature),
        )

    def test_a_file_edited_during_the_check_of_a_merge_refuses_the_merge_and_records_no_pass(
        self,
    ) -> None:
        feature, head, _, checkout, _ = self.conflicted()
        (checkout / "README.md").write_text("both\n")
        data = json.loads((checkout / "epicycle.json").read_text())
        data["check"] = "echo edited >>README.md"
        (checkout / "epicycle.json").write_text(json.dumps(data))
        git("add", "README.md", "epicycle.json", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-edit", cwd=checkout)
        self.assertIn("README.md", self.merge("--continue", "feat/x", ok=False).stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", self.ws / "main" / "app"), ""
        )
        self.assertEqual((checkout / "README.md").read_text(), "both\nedited\n")

    def refused_merge(
        self, feature: Path, head: str, checkout: Path, waiting: bool = False
    ) -> None:
        """Refuses a term in the merge, then follows the printed fix to the merge."""
        self.private_terms(self.ws, "acme")
        (checkout / "README.md").write_text("acme\n")
        git("add", "README.md", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-edit", cwd=checkout)
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn("README.md:1 in ", stderr)
        self.assertIn("'acme'", stderr)
        self.assertIn("epc worktree merge --continue feat/x", stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        (checkout / "README.md").write_text("both\n")

        def follow(printed: str, message: str) -> None:
            fix = re.search(r"run `(git -C [^`]+)`", printed)
            assert fix is not None, printed
            command = fix[1].replace("<message>", shlex.quote(message))
            run("sh", "-c", command, cwd=self.ws, env=self.env)

        follow(stderr, "chore: merge for Acme")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn("the message of ", stderr)
        follow(stderr, "chore: merge main")
        result = self.merge("--continue", "feat/x", ok=not waiting)
        self.assertNotIn("private term", result.stderr)
        self.assertNotEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_merge_refuses_a_private_term_in_a_repo_without_epicycle_json(
        self,
    ) -> None:
        feature, head, _, checkout, _ = self.conflicted("plain")
        self.refused_merge(feature, head, checkout)

    def test_epc_worktree_merge_refuses_a_private_term_where_the_push_waits_for_a_writer(
        self,
    ) -> None:
        feature, head, _, checkout, _ = self.conflicted()
        self.waiting_writer(self.ws)
        self.refused_merge(feature, head, checkout, waiting=True)

    def test_epc_worktree_merge_refuses_a_term_the_feature_holds_and_passes_once_the_fix_is_followed(
        self,
    ) -> None:
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: readme", cwd=feature)
        self.commit(feature, "acme.txt")
        self.push_commit("app", path="README.md")
        checkout = ws / ".tasks" / "feat/x" / "merge" / "app"

        def resolve() -> None:
            (checkout / "README.md").write_text("both\n")
            git("add", "README.md", cwd=checkout)
            git("-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-edit", cwd=checkout)

        self.merge("feat/x", ok=False)
        resolve()
        self.waiting_writer(ws)
        self.private_terms(ws, "acme")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn("ask the user to rewrite that commit", stderr)
        self.rewritten(feature)
        head = self.head("HEAD", feature)
        abort, redo = re.findall(r"`epc worktree merge ([^`]+)`", stderr)
        self.merge(*shlex.split(abort))
        self.merge(*shlex.split(redo), ok=False)
        resolve()
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertNotIn("private term", stderr)
        self.assertNotEqual(self.head("HEAD", feature), head)

    def test_without_origin_epc_worktree_merge_passes_a_term_the_base_holds_and_refuses_a_new_one(
        self,
    ) -> None:
        ws, feature = self.feature()
        primary = ws / "main" / "app"
        git("remote", "remove", "origin", cwd=primary)
        (feature / "README.md").write_text("feature\n")
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: readme", cwd=feature)
        (primary / "README.md").write_text("main\n")
        git("add", "-A", cwd=primary)
        self.commit(primary, "acme.txt")
        head = self.head("HEAD", feature)
        self.merge("feat/x", ok=False)
        self.refused_merge(feature, head, ws / ".tasks" / "feat/x" / "merge" / "app")

    def conflicting_feature(self) -> tuple[Path, Path]:
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        self.push_commit("app", path="README.md")
        return ws, feature

    def state(self, feature: Path) -> tuple[str, str, str, str, str, bool]:
        primary = self.ws / "main" / "app"
        return (
            git("for-each-ref", "refs/heads", cwd=primary),
            git("status", "--porcelain", cwd=feature),
            git("ls-files", "-s", cwd=feature),
            git("worktree", "list", cwd=primary),
            git("for-each-ref", cwd=self.dir / "app.git"),
            (self.ws / ".tasks").exists(),
        )

    def test_epc_worktree_merge_clean_only_merges_a_base_that_merges_cleanly_as_epc_worktree_merge_does(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.merge("--clean-only", "feat/x")
        self.assert_merged(feature, head, main)

    def test_epc_worktree_merge_clean_only_refuses_a_conflicting_base_changing_nothing(
        self,
    ) -> None:
        ws, feature = self.conflicting_feature()
        before = self.state(feature)
        for shown, args, named in (
            ("a branch, naming the paths and the merge in one line", ("feat/x",), "feat/x"),
            ("a branch and a base, naming the merge of both", ("feat/x", "main"), "feat/x main"),
        ):
            with self.subTest(shown):
                stderr = self.merge("--clean-only", *args, ok=False).stderr
                self.assertIn(
                    f"feat/x: conflicts with main in README.md; run `epc worktree merge {named}`",
                    stderr,
                )
                self.assertEqual(stderr.count("\n"), 1, stderr)
                self.assertEqual(self.state(feature), before)
                self.assertFalse((ws / ".tasks").exists())

    def test_epc_worktree_merge_clean_only_refusal_names_the_repo_in_a_workspace_of_several_repos(
        self,
    ) -> None:
        self.workspace("app", "lib")
        ws, feature = self.feature("feat/x", "--repo", "app")
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        self.push_commit("app", path="README.md")
        stderr = self.merge("--clean-only", "feat/x", "--repo", "app", ok=False).stderr
        self.assertIn("run `epc worktree merge feat/x --repo app`", stderr)

    def test_a_feature_holding_its_base_refuses_a_merge_an_abort_and_a_task_named_merge(
        self,
    ) -> None:
        ws, feature = self.feature()
        before = self.state(feature)

        def kept() -> None:
            self.assertEqual(self.state(feature), before)
            self.assertFalse((ws / ".tasks").exists())
            self.assertTrue(feature.is_dir())

        for shown, args, said in (
            ("a merge", ("feat/x",), "feat/x of app holds main already; nothing to merge"),
            (
                "a clean-only merge",
                ("--clean-only", "feat/x"),
                "feat/x of app holds main already; nothing to merge",
            ),
        ):
            with self.subTest(shown):
                self.assertIn(said, self.merge(*args, ok=False).stderr)
                kept()
        with self.subTest("an abort with no merge under way"):
            self.assertEqual(
                self.merge("--abort", "feat/x", ok=False).stderr,
                "epc worktree merge: no merge into feat/x is under way: no repo holds "
                "task/feat/x/merge\n",
            )
            kept()
        refusal = "merge names no task; write <repo>#<n>.<k>\n"
        for action, args in (("start", ()), ("finish", ("-m", "feat: land"))):
            with self.subTest(f"epc task {action} of a task named merge"):
                self.assertEqual(
                    self.refused("merge", "feat/x", *args, cwd=ws, command="task", action=action),
                    f"epc task {action}: {refusal}",
                )
                kept()

    def test_epc_worktree_remove_of_a_feature_with_a_merge_under_way_names_epc_worktree_merge_abort(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        stderr = self.refused("feat/x", cwd=self.ws, action="remove")
        self.assertTrue(
            stderr.startswith(
                f"epc worktree remove: feat/x holds a merge under way at {checkout}; run "
                "`epc worktree merge --continue feat/x`, or "
                "`epc worktree merge --abort feat/x`; "
            ),
            stderr,
        )
        self.assertNotIn("epc worktree remove <task>", stderr)
        self.assertTrue(checkout.is_dir())
        self.merge("--abort", "feat/x")
        self.assertNotIn("merge under way", self.refused("feat/x", cwd=self.ws, action="remove"))

    def test_epc_worktree_merge_abort_feat_x_removes_the_merges_folder_and_branch_feat_x_unchanged(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        out = self.merge("--abort", "feat/x").stdout
        self.assertIn("epc: dropping task/feat/x/merge of app at ", out)
        self.assertIn("epc: dropped the merge into feat/x; feat/x stays as it is\n", out)
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/feat/x/merge", self.branches(self.ws))
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(self.head("feat/x", self.ws / "main" / "app"), head)
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")

    def test_epc_worktree_merge_abort_drops_a_conflicted_merge_its_merge_head_included(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        merge_head = Path(
            git("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD", cwd=checkout)
        )
        self.assertTrue(merge_head.exists())
        self.merge("--abort", "feat/x")
        self.assertFalse(merge_head.exists())
        self.assertEqual(list((self.ws / "main" / "app" / ".git").rglob("MERGE_HEAD")), [])
        self.assertNotIn(
            "merge", git("worktree", "list", "--porcelain", cwd=self.ws / "main" / "app")
        )
        self.merge_moved_main_again(feature, head)

    def merge_moved_main_again(self, feature: Path, head: str) -> None:
        self.merge("feat/x", ok=False)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        self.merge("--continue", "feat/x")
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "HEAD", cwd=feature).split()[1], head
        )

    def test_epc_worktree_merge_continue_refuses_a_branch_holding_more_than_the_merge_commit(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        merged = self.head("HEAD", checkout)
        self.commit(checkout, "extra.txt")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            f"task/feat/x/merge holds 2 commits on feat/x, which takes only the merge commit; run "
            f"`git -C {checkout} reset --soft {merged[:12]}",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertTrue(checkout.is_dir())

    def test_epc_worktree_merge_continue_refuses_a_branch_whose_commit_merges_no_base(self) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        git("merge", "--abort", cwd=checkout)
        self.commit(checkout, "extra.txt")
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge holds no merge of main on the head of feat/x; run "
            "`epc worktree merge --abort feat/x`, then `epc worktree merge feat/x main`",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_merge_merges_the_branch_the_features_pr_targets_by_default(self) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature()
        head = self.head("HEAD", feature)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        host.pull("example/app", 7, "alice", head="feat/x", base="feat/parent", draft=True)
        self.env = dict(self.env, **host.env())
        self.merge("feat/x")
        self.assert_merged(
            feature, head, self.head("feat/parent", ws / "main" / "app"), "feat/parent"
        )

    def hosted(self, ws: Path) -> HostStub:
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        self.env = dict(self.env, **host.env())
        return host

    def side_merge(self) -> tuple[Path, str, str, Path]:
        """Returns (the feature worktree, its head, side's head, the merge's task worktree),
        side's branch gone from origin after the merge began."""
        ws, feature = self.feature()
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head, side = (
            self.head("HEAD", feature),
            self.push_commit("app", branch="side", path="README.md"),
        )
        self.merge("feat/x", "side", ok=False)
        git("push", "-q", "origin", ":side", cwd=self.dir / "app-scratch")
        git("update-ref", "-d", "refs/remotes/origin/side", cwd=ws / "main" / "app")
        return feature, head, side, ws / ".tasks" / "feat/x" / "merge" / "app"

    def commit_merge(self, checkout: Path) -> None:
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)

    def ready_pull(self) -> None:
        host = self.hosted(self.ws)
        host.permission("example/app", "alice", "write")
        host.pull("example/app", 7, "alice", head="feat/x")

    def test_epc_worktree_merge_refuses_a_feature_whose_pr_is_ready_naming_epc_pr_draft(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.ready_pull()
        before = self.state(feature)
        for shown, args, rerun in (
            ("a merge", ("feat/x",), "feat/x"),
            ("a clean-only merge", ("--clean-only", "feat/x"), "feat/x --clean-only"),
        ):
            with self.subTest(shown):
                self.assertEqual(
                    self.merge(*args, ok=False).stderr,
                    "epc worktree merge: example/app#7 is ready; run `epc pr draft 7`, then "
                    f"`epc worktree merge {rerun} --repo app` again\n",
                )
                self.assertEqual(self.state(feature), before)
                self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_worktree_merge_continue_refuses_a_feature_whose_pr_is_ready_and_keeps_the_merge(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        self.commit_merge(checkout)
        self.ready_pull()
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "example/app#7 is ready; run `epc pr draft 7`, then `epc worktree merge --continue feat/x` again",
            stderr,
        )
        self.assertTrue(checkout.is_dir())
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_merge_of_a_feature_whose_prs_the_host_leaves_unread_warns_once_and_merges(
        self,
    ) -> None:
        ws, feature = self.feature()
        head, main = self.head("HEAD", feature), self.push_commit("app")
        host = self.hosted(self.ws)
        host.deny("/repos/example/app/pulls", 503, "unavailable")
        out = self.merge("feat/x").stdout
        self.assertEqual(out.count("went unread"), 1, out)
        self.assert_merged(feature, head, main)

    def test_epc_worktree_merge_pushes_no_finished_merge_to_the_branch_of_a_ready_pr(self) -> None:
        feature, head, main = self.moved_main()
        self.merge("feat/x")
        git("update-ref", "-d", "refs/heads/feat/x", cwd=self.dir / "app.git")
        git("fetch", "-q", "--prune", "origin", cwd=feature)
        self.ready_pull()
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertIn("example/app#7 is ready; run `epc pr draft 7`", stderr)
        self.assertNotIn("feat/x", git("branch", "--list", "feat/x", cwd=self.dir / "app.git"))

    def test_epc_worktree_merge_continue_merges_a_base_whose_branch_went(self) -> None:
        feature, head, side, checkout = self.side_merge()
        self.commit_merge(checkout)
        self.merge("--continue", "feat/x")
        self.assert_merged(feature, head, side, "side")

    def test_epc_worktree_merge_continue_names_the_base_by_its_recorded_name(self) -> None:
        feature, head, side, checkout = self.side_merge()
        git("merge", "--abort", cwd=checkout)
        self.commit(checkout, "extra.txt")
        self.assertIn(
            "task/feat/x/merge holds no merge of side on the head of feat/x; run ",
            self.merge("--continue", "feat/x", ok=False).stderr,
        )

    def test_epc_worktree_merge_continue_refuses_a_merge_whose_second_parent_lies_outside_the_recorded_base_commit_naming_the_redo(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        scratch = self.dir / "app-scratch"
        self.commit(scratch, "later.txt")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=scratch)
        later = self.head("HEAD", scratch)
        git("merge", "--abort", cwd=checkout)
        git("fetch", "-q", "origin", cwd=checkout)
        git("merge", "-q", "--no-ff", "-s", "ours", "-m", "feat: merge later", later, cwd=checkout)
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge holds no merge of main on the head of feat/x; run "
            "`epc worktree merge --abort feat/x`, then `epc worktree merge feat/x main`",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def stacked(self, merged_into: str = "feat/mid") -> tuple[Path, str, str, HostStub]:
        """Returns (the feature worktree, its head, merged_into's head, the host):
        feat/x holds the base feat/parent, whose feature merged into the open feature feat/mid."""
        ws, mid = self.feature("feat/mid")
        self.commit(mid, "mid.txt")
        git("push", "-q", "origin", "feat/mid", cwd=mid)
        ws, parent = self.feature("feat/parent", "--base", "feat/mid")
        self.commit(parent, "parent.txt")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        head = self.head("HEAD", feature)
        self.commit(mid, "mid-more.txt")
        git("push", "-q", "origin", "feat/mid", cwd=mid)
        host = self.hosted(ws)
        host.issue("example/app", 18, "alice", title="`feat/mid`: a feature")
        host.issue(
            "example/app",
            17,
            "alice",
            title="`feat/parent`: a base",
            body="- Base: #18",
            state="closed",
        )
        host.issue("example/app", 19, "alice", title="`feat/x`: a feature", body="- Base: #17")
        host.pull("example/app", 40, "alice", head="feat/parent", body="- Closes #17", merged=True)
        return feature, head, self.head("feat/mid", ws / "main" / "app"), host

    def test_epc_worktree_merge_of_a_feature_whose_recorded_base_merged_takes_the_feature_holding_it(
        self,
    ) -> None:
        feature, head, mid, host = self.stacked()
        self.merge("feat/x")
        with self.subTest("it merges the other open feature's branch"):
            self.assert_merged(feature, head, mid, "feat/mid")
        with self.subTest("the recorded base and the issue's Base line stay"):
            self.assertEqual(
                git("config", "--get", "branch.feat/x.epicycleBase", cwd=self.ws / "main" / "app"),
                "feat/parent",
            )
            self.assertEqual(host.answers["/repos/example/app/issues/19"]["body"], "- Base: #17")

    def test_epc_worktree_merge_takes_the_base_an_open_pr_targets_over_the_recorded_base(
        self,
    ) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        head = self.head("HEAD", feature)
        main = self.push_commit("app")
        host = self.hosted(ws)
        host.pull("example/app", 7, "alice", head="feat/x", base="main", draft=True)
        self.merge("feat/x")
        self.assert_merged(feature, head, main)

    def test_epc_worktree_merge_continue_merges_a_merged_base_whose_branch_epc_sync_removed(
        self,
    ) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "-u", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head = self.head("HEAD", feature)
        (parent / "README.md").write_text("parent\n")
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "feat: parent readme", cwd=parent)
        git("push", "-q", "-u", "origin", "feat/parent", cwd=parent)
        tip = self.head("HEAD", parent)
        self.merge("feat/x", ok=False)
        git(
            "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "feat/parent:main", cwd=parent
        )
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", ":feat/parent", cwd=parent)
        self.epc("sync", cwd=ws)
        self.assertNotIn("feat/parent", self.branches(ws))
        self.commit_merge(ws / ".tasks" / "feat/x" / "merge" / "app")
        self.merge("--continue", "feat/x")
        self.assert_merged(feature, head, tip, "feat/parent")

    def merged_parent(self, gone: bool) -> None:
        ws, parent = self.feature("feat/parent")
        self.commit(parent, "parent.txt")
        git("push", "-q", "-u", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        head = self.head("HEAD", feature)
        main = self.push_commit("app")
        if gone:
            primary = ws / "main" / "app"
            git("worktree", "remove", "--force", str(parent), cwd=primary)
            git("branch", "-q", "-D", "feat/parent", cwd=primary)
            git(
                "-c",
                "core.hooksPath=/dev/null",
                "push",
                "-q",
                "origin",
                ":feat/parent",
                cwd=primary,
            )
            git("update-ref", "-d", "refs/remotes/origin/feat/parent", cwd=primary)
        host = self.hosted(ws)
        host.issue("example/app", 17, "alice", title="`feat/parent`: a base", state="closed")
        host.pull("example/app", 40, "alice", head="feat/parent", body="- Closes #17", merged=True)
        self.merge("feat/x")
        self.assert_merged(feature, head, main)

    def test_epc_worktree_merge_of_a_feature_whose_recorded_base_merged_takes_origins_default_branch_the_branch_kept(
        self,
    ) -> None:
        self.merged_parent(gone=False)

    def test_epc_worktree_merge_of_a_feature_whose_recorded_base_merged_takes_origins_default_branch_the_branch_gone(
        self,
    ) -> None:
        self.merged_parent(gone=True)

    def test_epc_worktree_merge_refuses_a_held_base_it_cannot_settle_naming_the_rerun_with_the_base_given(
        self,
    ) -> None:
        ws, parent = self.feature("feat/parent")
        git("push", "-q", "origin", "feat/parent", cwd=parent)
        ws, feature = self.feature("feat/x", "--base", "feat/parent")
        host = self.hosted(ws)
        host.deny("/repos/example/app/pulls", 500, "down")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertIn("run `epc worktree merge feat/x feat/parent --repo app`", stderr)
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_worktree_merge_continue_runs_the_check_and_refuses_a_failing_one_leaving_the_feature_unchanged(
        self,
    ) -> None:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = "echo RANCHECK; exit 3"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        feature = self.ws / "feat/x" / "plain"
        (feature / "README.md").write_text("feature\n")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: change the readme",
            cwd=feature,
        )
        head = self.head("HEAD", feature)
        self.push_commit("plain", path="README.md")
        self.merge("feat/x", ok=False)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "plain"
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-edit", cwd=checkout)
        result = self.merge("--continue", "feat/x", ok=False)
        self.assertIn("RANCHECK", result.stdout)
        self.assertIn(
            "the check `echo RANCHECK; exit 3` failed (exit 3); feat/x stays as it is: fix it in "
            f"{checkout}, then run `git -C {checkout} add -A && git -C {checkout} commit "
            "--amend --no-edit`, then `epc worktree merge --continue feat/x`",
            result.stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertTrue(checkout.is_dir())

    def test_epc_worktree_merge_refuses_a_feature_worktree_holding_uncommitted_changes_before_cutting_its_task(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        (feature / "loose.txt").write_text("loose\n")
        self.assertIn(f"{feature} holds uncommitted changes", self.merge("feat/x", ok=False).stderr)
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertNotIn("task/feat/x/merge", self.branches(self.ws))

    def test_epc_worktree_merge_of_a_fresh_feature_on_a_base_whose_head_is_a_merge_names_nothing_to_merge_and_pushes_nothing(
        self,
    ) -> None:
        self.workspace("app")
        scratch = self.dir / "app-scratch"
        run("git", "clone", "-q", self.dir / "app.git", scratch, cwd=self.dir)
        git("checkout", "-q", "-b", "side", cwd=scratch)
        self.commit(scratch, "side.txt")
        git("checkout", "-q", "main", cwd=scratch)
        self.commit(scratch, "main.txt")
        git("merge", "-q", "--no-ff", "-m", "Merge branch 'side'", "side", cwd=scratch)
        git("push", "-q", "origin", "main", cwd=scratch)
        ws, feature = self.feature()
        self.assertEqual(
            len(git("rev-list", "--parents", "-n", "1", "HEAD", cwd=feature).split()), 3
        )
        self.assertIn(
            "feat/x of app holds main already; nothing to merge",
            self.merge("feat/x", ok=False).stderr,
        )
        self.assertEqual(
            run(
                "git",
                "rev-parse",
                "--verify",
                "-q",
                "refs/heads/feat/x",
                cwd=self.dir / "app.git",
                env=self.env,
                check=False,
            ).returncode,
            1,
        )

    def test_epc_worktree_merge_fast_forwards_the_feature_branch_from_origin_before_it_merges_the_base(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        moved = self.advance()
        main = self.push_commit("app")
        self.merge("feat/x")
        self.assert_merged(feature, moved, main)

    def test_epc_worktree_merge_refuses_a_feature_branch_diverged_from_origins_naming_the_commits_origin_lacks_and_the_fix(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.publish(feature)
        self.commit(feature, "local.txt")
        local = self.head("HEAD", feature)
        self.advance()
        self.push_commit("app")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn(
            f"feat/x holds {local[:12]}, which origin's lacks; the user runs "
            f"`git -C {ws / 'main' / 'app'} branch feat/x-local feat/x` to keep them, then `git -C {feature} "
            "reset --keep origin/feat/x` to move feat/x back",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), local)
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_worktree_merge_keeps_the_task_worktree_where_origins_feature_branch_moves_during_its_push_naming_the_merges_redo(
        self,
    ) -> None:
        ws, feature = self.feature()
        # check.commit runs at the merge's commit, after the fetch of origin and ahead of the push.
        self.checking(feature, {"commit": self.mover(1)})
        self.publish(feature)
        self.push_commit("app")
        stderr = self.merge("feat/x", ok=False).stderr
        checkout = ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn("origin/feat/x moved: ", stderr)
        self.assertIn(
            f"; the merge stays in {checkout}: run `epc worktree merge --abort feat/x`, then "
            "`epc worktree merge feat/x main`",
            stderr,
        )
        self.assertTrue(checkout.is_dir())
        self.assertEqual(
            self.head("feat/x", ws / "main" / "app"),
            git("rev-parse", "feat/x", cwd=self.dir / "app.git"),
        )
        self.assertEqual(self.message_of("feat/x", feature), "feat: move 0")

    def test_epc_worktree_merge_keeps_the_task_worktree_and_the_feature_branch_where_origin_refuses_the_push_naming_the_fix_in_one_line(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.deny_pushes(self.dir / "app.git")
        stderr = self.merge("feat/x", ok=False).stderr
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn("the remote refuses every push", stderr)
        self.assertIn(
            f"feat/x and the merge in {checkout} stay as they were: once origin takes the push, run `epc worktree merge "
            "--continue feat/x` again",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(self.head("feat/x", self.ws / "main" / "app"), head)
        self.assertTrue(checkout.is_dir())

    def test_epc_worktree_merge_with_the_feature_branch_ahead_of_origins_names_the_fix_of_a_refused_push_not_the_redo(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.commit(feature, "local.txt")
        head = self.head("HEAD", feature)
        self.push_commit("app")
        self.deny_pushes(self.dir / "app.git")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn(
            "stay as they were: once origin takes the push, run `epc worktree merge --continue "
            "feat/x` again",
            stderr,
        )
        self.assertNotIn("--abort", stderr)
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_worktree_merge_whose_feature_worktree_blocks_the_fast_forward_after_the_push_names_the_cause_and_finishes_on_continue(
        self,
    ) -> None:
        ws, feature = self.feature()
        head, main = self.head("HEAD", feature), self.push_commit("app")
        hook = self.dir / "app.git" / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\necho x >{feature}/more.txt\n")
        hook.chmod(0o755)
        stderr = self.merge("feat/x", ok=False).stderr
        commit = git("rev-parse", "feat/x", cwd=self.dir / "app.git")
        self.assertEqual(len(unannounced(stderr)), 1, stderr)
        self.assertIn(
            f"; origin/feat/x holds the commit {commit[:12]}, and feat/x stays behind origin/feat/x: the user "
            f"clears what blocks the fast-forward in {feature}, then run `epc worktree merge --continue "
            "feat/x`\n",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        (feature / "more.txt").unlink()
        out = self.merge("--continue", "feat/x").stdout
        self.assertIn(f"epc: feat/x holds the merge of main as {commit[:12]} already", out)
        self.assert_merged(feature, head, main)

    def test_epc_worktree_merge_continue_after_merge_abort_names_the_redo_despite_an_earlier_merge(
        self,
    ) -> None:
        feature, head, main = self.moved_main()
        self.merge("feat/x")
        merged = self.head("HEAD", feature)
        clone = self.scratch()
        (clone / "work.txt").write_text("main side\n")
        git("add", "-A", cwd=clone)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: change the work", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        self.assertIn("conflicts in work.txt", self.merge("feat/x", ok=False).stderr)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        git("merge", "--abort", cwd=checkout)
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge holds no merge of main on the head of feat/x; run "
            "`epc worktree merge --abort feat/x`, then `epc worktree merge feat/x main`",
            stderr,
        )
        self.assertNotIn("already", stderr)
        self.assertTrue(checkout.is_dir())
        self.assertEqual(self.head("HEAD", feature), merged)

    def test_epc_worktree_merge_continue_refuses_a_merge_built_on_a_feature_head_origin_has_moved_past_naming_the_merges_redo(
        self,
    ) -> None:
        feature, head, main, checkout, _ = self.conflicted()
        self.publish(feature)
        (checkout / "README.md").write_text("both\n")
        git("add", "README.md", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        moved = self.advance()
        stderr = self.merge("--continue", "feat/x", ok=False).stderr
        self.assertIn(
            "task/feat/x/merge holds no merge of main on the head of feat/x; run "
            "`epc worktree merge --abort feat/x`, then `epc worktree merge feat/x main`",
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), moved)
        self.assertTrue(checkout.is_dir())


class SquashTest(WorktreeTestCase):
    """A base that squash-merged a parent: the merged PRs of a host stub, origin a bare repo."""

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
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", f"feat: write {name}", cwd=checkout)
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
        self.epc("worktree", "add", name, *(["--take"] if on_origin else []), cwd=self.ws)
        return self.ws / name / "app"

    def squash(self, number: int, clone: Path, fork: bool = False) -> str:
        """Squash-merges the head of clone into main as PR number; returns the squash commit."""
        head, name = self.head("HEAD", clone), git("branch", "--show-current", cwd=clone)
        git("push", "-q", "origin", f"HEAD:refs/pull/{number}/head", cwd=clone)
        lander = self.scratch()
        git("fetch", "-q", "origin", f"refs/pull/{number}/head", cwd=lander)
        git("merge", "-q", "--squash", "FETCH_HEAD", cwd=lander)
        git(
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", f"feat: land (#{number})", cwd=lander
        )
        git("push", "-q", "origin", "main", cwd=lander)
        squash = self.head("HEAD", lander)
        self.merged_pull(number, name, head, squash, head_repo="bob/app" if fork else None)
        return squash

    def merged_pull(
        self, number: int, name: str, head: str, commit: str, head_repo: str | None = None
    ) -> None:
        self.host.pull(
            "example/app",
            number,
            "alice",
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
        result = self.epc("worktree", "merge", *args, cwd=self.ws, check=False)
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

    def test_a_child_takes_its_squashed_parent_in_one_merge_keeping_mains_later_change(
        self,
    ) -> None:
        parent, child = self.stacked()
        head = self.head("HEAD", child)
        # A commit of the PR that the child never fetched, then main undoes the parent's line.
        fork = self.scratch()
        git("checkout", "-q", "feat/parent", cwd=fork)
        later = self.line(fork, "parent", "later")
        self.squash(7, fork, fork=True)
        main = self.on_main("later", "one")
        self.merge("feat/x")
        self.assertEqual(git("cat-file", "-t", later, cwd=self.main), "commit")
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "HEAD", cwd=child).split()[1:], [head, main]
        )
        self.assertEqual(self.lines(child)[0], "one")
        self.assertEqual(self.changed(child), ["child.txt"])

    def revert(self, commit: str, name: str = "main") -> Path:
        """Reverts commit of main on the branch name, new but for main. Returns the clone."""
        clone = self.scratch() if name == "main" else self.branch(name)
        git("-c", "core.hooksPath=/dev/null", "revert", "--no-edit", commit, cwd=clone)
        self.pushed(clone)
        return clone

    def test_a_squash_merged_branch_takes_no_merge_and_goes_into_none(self) -> None:
        parent, child = self.stacked()
        own = self.taken("feat/parent")
        # A commit past the merged PR leaves the branch finished.
        self.write(own, "later.txt", "later\n")
        head = self.head("HEAD", own)
        squash = self.squash(7, parent)
        for name in ("squash-merged", "reverted, the feature holding the squash commit"):
            with self.subTest(name):
                if name != "squash-merged":
                    self.revert(squash)
                refused = self.merge("feat/parent", ok=False).stderr
                self.assertIn("example/app#7", refused)
                self.assertIn("`epc worktree add <branch>`", refused)
                self.assertEqual(self.head("HEAD", own), head)
                before = self.head("HEAD", child)
                refused = self.merge("feat/x", "feat/parent", ok=False).stderr
                self.assertIn("example/app#7", refused)
                self.assertEqual(self.head("HEAD", child), before)
                self.assertFalse((self.ws / ".tasks").exists())
                (fix,) = re.findall(r"`epc ([^`]*)`", refused)
                self.epc(*shlex.split(fix), cwd=self.ws)
                self.assertEqual(self.changed(child), ["child.txt"])
        with self.subTest("the feature holds the revert, so no merge is named"):
            refused = self.merge("feat/x", "feat/parent", ok=False).stderr
            self.assertIn("example/app#7", refused)
            self.assertNotIn("`", refused)

    def test_a_reverts_revert_keeps_the_work_past_main_and_gives_it_to_a_stacked_feature(
        self,
    ) -> None:
        parent, child = self.stacked()
        undone = self.head("HEAD", self.revert(self.squash(7, parent)))
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "one")
        self.revert(undone, "feat/again")
        self.on_main("five", "main")
        again = self.taken("feat/again")
        self.merge("feat/again")
        self.assertEqual(self.lines(again), ["parent", "two", "three", "four", "main"])
        self.assertEqual(self.changed(again), ["lines.txt"])
        self.squash(9, again)
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "parent")
        self.assertEqual(self.changed(child), ["child.txt"])

    def test_a_new_branch_named_like_a_merged_one_takes_its_squashed_parent_in_one_merge(
        self,
    ) -> None:
        old = self.branch("feat/x")
        self.write(old, "old.txt", "old\n")
        self.squash(6, old)
        git("branch", "-qD", "feat/x", cwd=self.bare)
        parent, child = self.stacked()
        self.squash(7, parent)
        self.on_main("parent", "one")
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "one")
        self.assertEqual(self.changed(child), ["child.txt"])

    def test_a_forks_merged_pr_from_a_branch_of_the_same_name_finishes_no_branch(self) -> None:
        _, child = self.stacked()
        self.squash(7, child, fork=True)
        self.write(child, "later.txt", "later\n")
        self.merge("feat/x")
        self.assertEqual(self.changed(child), ["later.txt"])
        own = self.branch("feat/y")
        self.write(own, "y.txt", "y\n")
        self.squash(8, own)
        head = self.write(own, "more.txt", "more\n")
        self.pushed(own)
        git("fetch", "-q", "origin", cwd=self.main)
        self.host.pull("example/app", 9, "alice", head="feat/y", head_repo="bob/app", sha=head)
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()
            gates, _ = items.held(session, session.pull("example/app", 9), self.ws)
        self.assertNotIn("example/app#8", " ".join(gates))

    def test_a_command_sees_a_squash_merge_fetched_after_its_first_read(self) -> None:
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        git("fetch", "-q", "origin", cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ws = config.load_workspace(self.ws)
            sides = ("origin/feat/parent", "origin/main")
            self.assertEqual(worktree.counted_squashes(ws, "app", *sides), [])
            squash = self.squash(7, parent)
            self.assertEqual(worktree.counted_squashes(ws, "app", *sides), [])
            git("fetch", "-q", "origin", cwd=self.main)
            found = worktree.counted_squashes(ws, "app", *sides)
        self.assertEqual([entry.commit for entry in found], [squash])

    def test_the_merge_keeps_mains_change_wherever_the_squash_commit_comes_from(self) -> None:
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        self.pushed(parent)
        with self.subTest("a ready PR's head taken before its squash merge"):
            child = self.taken("feat/early")
            self.write(child, "early.txt", "early\n")
            git("merge", "-q", "--no-ff", "--no-edit", "origin/feat/parent", cwd=child)
            self.pushed(child)
            stacked = self.branch("feat/y", "feat/parent")
            self.write(stacked, "y.txt", "y\n")
            self.pushed(stacked)
            self.squash(7, parent)
            self.on_main("parent", "one")
            self.merge("feat/early")
            self.assertEqual(self.lines(child)[0], "one")
        with self.subTest("another feature brings the squash commit"):
            through = self.branch("feat/through")
            self.pushed(through)
            child = self.taken("feat/y")
            self.merge("feat/y", "feat/through")
            self.assertEqual(self.lines(child)[0], "one")
        with self.subTest("the feature holds the squash commit, the base the parent's commits"):
            child = self.taken("feat/after")
            self.write(child, "after.txt", "after\n")
            sibling = self.branch("feat/z", "feat/parent")
            self.write(sibling, "z.txt", "z\n")
            self.pushed(sibling)
            self.merge("feat/after", "feat/z")
            self.assertEqual(self.lines(child)[0], "one")

    def test_two_features_that_took_main_merge_without_a_conflict(self) -> None:
        parent, child = self.stacked()
        sibling = self.branch("feat/s", "feat/parent")
        self.write(sibling, "s.txt", "s\n")
        self.pushed(sibling)
        self.squash(7, parent)
        self.on_main("five", "main")
        self.taken("feat/s")
        self.merge("feat/x")
        self.merge("feat/s")
        self.line(child, "parent", "child")
        self.merge("feat/x", "feat/s")
        self.assertEqual(self.lines(child)[0], "child")
        self.assertTrue((child / "s.txt").is_file())

    def test_a_conflict_stops_the_merge_once_abort_drops_it_and_continue_finishes_it(self) -> None:
        parent, child = self.stacked()
        self.squash(7, parent)
        self.on_main("parent", "main")
        self.line(child, "parent", "child")
        head = self.head("HEAD", child)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "app"
        self.assertIn("conflicts in lines.txt", self.merge("feat/x", ok=False).stderr)
        self.merge("--abort", "feat/x")
        self.assertEqual(self.head("HEAD", child), head)
        self.assertFalse(checkout.exists())
        self.merge("feat/x", ok=False)
        self.write(checkout, "lines.txt", self.LINES.replace("one", "both"))
        self.merge("--continue", "feat/x")
        self.assertEqual(self.lines(child)[0], "both")
        self.assertEqual(self.changed(child), ["child.txt", "lines.txt"])

    def test_a_merge_whose_base_holds_unread_merged_prs_refuses_leaving_the_feature(self) -> None:
        parent, child = self.stacked()
        self.squash(7, parent)
        head = self.head("HEAD", child)
        self.host.deny("/repos/example/app/pulls", 503, "unavailable")
        stderr = self.merge("feat/x", ok=False).stderr
        self.assertIn("the merged PRs of app went unread", stderr)
        self.assertIn("run `epc worktree merge feat/x --repo app` again", stderr)
        self.assertEqual(self.head("HEAD", child), head)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_a_parent_merged_by_a_merge_commit_gives_a_plain_merge(self) -> None:
        parent, child = self.stacked()
        head = self.head("HEAD", parent)
        lander = self.scratch()
        git("merge", "-q", "--no-ff", "--no-edit", "origin/feat/parent", cwd=lander)
        self.pushed(lander)
        self.merged_pull(7, "feat/parent", head, self.head("HEAD", lander))
        main = self.on_main("parent", "main")
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "main")
        self.assertEqual(self.head("HEAD^2", child), main)

    def test_epc_sync_removes_a_squash_merged_feature_and_keeps_one_holding_a_later_commit(
        self,
    ) -> None:
        done, further = self.taken("feat/done"), self.taken("feat/further")
        for number, checkout in enumerate((done, further), 7):
            self.write(checkout, f"{number}.txt", "work\n")
            git("push", "-q", "-u", "origin", f"feat/{checkout.parent.name}", cwd=checkout)
            self.squash(number, checkout)
        self.write(further, "later.txt", "later\n")
        git("push", "-q", "origin", "feat/further", cwd=further)
        # A new open PR changes neither answer.
        for number, checkout in enumerate((done, further), 17):
            head, name = self.head("HEAD", checkout), f"feat/{checkout.parent.name}"
            self.host.pull("example/app", number, "alice", head=name, sha=head, draft=True)
        run = self.epc("sync", cwd=self.ws, check=False)
        (kept,) = [line for line in run.stdout.splitlines() if f"kept {further.parent}" in line]
        refused = self.merge("feat/further", ok=False).stderr.strip()
        self.assertIn("example/app#8", refused)
        self.assertTrue(kept.endswith(refused.partition(": ")[2]), kept)
        self.assertFalse(done.exists())
        self.assertTrue(further.exists())
        self.assertEqual(
            self.branches(self.ws),
            ["feat/further", "main"],
        )

    def test_epc_sync_and_worktree_remove_keep_a_branch_while_the_merged_prs_go_unread(
        self,
    ) -> None:
        done = self.taken("feat/done")
        self.write(done, "done.txt", "work\n")
        git("push", "-q", "-u", "origin", "feat/done", cwd=done)
        self.host.deny("/repos/example/app/pulls", 503, "unavailable")
        self.epc("sync", cwd=self.ws, check=False)
        stderr = self.refused("feat/done", cwd=self.ws, action="remove")
        self.assertIn("the merged PRs unread", stderr)
        self.assertIn("run `epc worktree remove feat/done` again", stderr)
        self.assertIn("feat/done", self.branches(self.ws))
        self.assertTrue(done.is_dir())

    def test_a_merge_refuses_where_git_reads_no_replacement(self) -> None:
        parent, child = self.stacked()
        self.squash(7, parent)
        self.on_main("parent", "main")
        head = self.head("HEAD", child)
        git("config", "core.useReplaceRefs", "false", cwd=self.main)
        self.assertIn("core.useReplaceRefs", self.merge("feat/x", ok=False).stderr)
        self.assertEqual(self.head("HEAD", child), head)

    def test_a_patch_stacked_on_a_squash_merged_patch_finishes_its_own_work(self) -> None:
        parent = self.taken("fix/p")
        (parent / "p.txt").write_text("parent\n")
        git("add", "-A", cwd=parent)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fix: parent\n\nTask: #0.1",
            cwd=parent,
        )
        git("push", "-q", "-u", "origin", "fix/p", cwd=parent)
        self.epc("worktree", "add", "fix/c", "--base", "fix/p", cwd=self.ws)
        self.epc("task", "start", "app#0.1", "fix/c", cwd=self.ws)
        task = self.ws / ".tasks" / "fix/c" / "app-0.1" / "app"
        self.commit(task, "c.txt")
        self.squash(7, parent)
        git("branch", "-qD", "fix/p", cwd=self.bare)
        self.epc("sync", cwd=self.ws, check=False)
        sections = self.dir / "sections.md"
        sections.write_text("## Delivers\n\n- the child's work\n")
        args = ["app#0.1", "fix/c", "-m", "fix: child", "--file", sections]
        run = self.epc("task", "finish", *args, cwd=self.ws, check=False)
        self.assertNotIn("already", run.stdout)
        self.assertEqual(
            git("show", "fix/c:c.txt", cwd=self.main), "c.txt", run.stdout + run.stderr
        )

    def test_epc_sync_names_no_parents_task_on_a_child(self) -> None:
        for number, branch in ((18, "feat/parent"), (19, "feat/x")):
            self.host.issue(
                "example/app",
                number,
                "alice",
                title=f"`{branch}`: a feature",
                body=f"## Tasks\n\n- [ ] `#{number}.1` One: Planned",
                state="closed" if number == 18 else "open",
            )
        parent = self.branch("feat/parent")
        self.line(parent, "one", "parent")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-q",
            "--amend",
            "-m",
            "feat: parent\n\nTask: #18.1",
            cwd=parent,
        )
        self.pushed(parent)
        child = self.branch("feat/x", "feat/parent")
        self.write(child, "child.txt", "child\n")
        self.pushed(child)
        self.taken("feat/x")
        self.squash(7, parent)
        self.host.edit("example/app", 7, "2999-01-01T00:00:00Z", body="- Closes #18")
        run = self.epc("sync", cwd=self.ws, check=False)
        self.assertNotIn("Traceback", run.stderr)
        self.assertIn("feat/x", run.stdout)
        self.assertNotIn("app#18.1", run.stdout + run.stderr)

    def host_session(self) -> provider.Session:
        host = tracking.served(config.load_workspace(self.ws), "app")[0]
        assert host is not None
        return provider.session_of(host)

    def test_merged_pulls_reads_a_second_page_and_stops_at_since(self) -> None:
        stamps = ["2030-01-01T00:00:00Z"] * 99 + [
            f"{year}-01-01T00:00:00Z" for year in (2027, 2026, 2020)
        ]
        for number, stamp in enumerate(stamps, 1):
            self.host.pull("example/app", number, "alice", head=f"feat/{number}", merged=True)
            self.host.pulls["example/app"][number]["updated_at"] = stamp
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()

            def numbers(tip: str, since: str) -> set[int]:
                return {
                    pull.number for pull in session.merged_pulls("example/app", "main", tip, since)
                }

            self.assertEqual(numbers("one", "2029-01-01T00:00:00Z"), set(range(1, 100)))
            self.assertEqual([at for at in self.host.server.requests if "page=2" in at], [])
            # A tip of its own, so that one call reads both pages.
            self.assertEqual(numbers("two", "2025-01-01T00:00:00Z"), set(range(1, 102)))

    def landed_parent(self, message: str, child_message: str = "fix: child") -> Path:
        """fix/p's commit of message, the child fix/c's of child_message on it, fix/p squash-merged
        as PR 7 and fix/c holding main through epc. Returns fix/c's worktree."""
        parent = self.taken("fix/p")
        (parent / "p.txt").write_text("parent\n")
        git("add", "-A", cwd=parent)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", message, cwd=parent)
        git("push", "-q", "-u", "origin", "fix/p", cwd=parent)
        self.epc("worktree", "add", "fix/c", "--base", "fix/p", cwd=self.ws)
        child = self.ws / "fix/c" / "app"
        (child / "c.txt").write_text("child\n")
        git("add", "-A", cwd=child)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", child_message, cwd=child)
        git("push", "-q", "-u", "origin", "fix/c", cwd=child)
        self.squash(7, parent)
        self.merge("fix/c", "main")
        return child

    def test_a_patch_on_a_squash_merged_breaking_patch_is_ready_without_the_mark(self) -> None:
        clone = self.scratch()
        self.write(clone, "epicycle.json", "{}\n")
        self.pushed(clone)
        git("pull", "-q", "origin", "main", cwd=self.main)
        child = self.landed_parent(
            "fix!: parent\n\nBREAKING CHANGE: gone.\n\nTask: #0.1", "fix: child\n\nTask: #0.1"
        )
        head = self.head("HEAD", child)
        self.host.pull("example/app", 8, "alice", head="fix/c", sha=head, title="fix: child")
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()
            pull = session.pull("example/app", 8)
            ws = config.load_workspace(self.ws)
            self.assertEqual(review.message_gates(session, ws, pull, self.main, "8"), [])

    def test_a_draft_and_a_ready_sibling_clean_past_their_squashed_parent_raise_no_conflict(
        self,
    ) -> None:
        parent, child = self.stacked()
        sibling = self.branch("feat/s", "feat/parent")
        self.write(sibling, "s.txt", "s\n")
        self.pushed(sibling)
        self.squash(7, parent)
        self.on_main("parent", "main")
        other = self.taken("feat/s")
        self.merge("feat/x")
        self.merge("feat/s")
        self.line(child, "main", "child")
        self.pushed(child)
        for number, checkout, draft in ((20, child, True), (21, other, False)):
            head = self.head("HEAD", checkout)
            self.host.pull(
                "example/app",
                number,
                "alice",
                head=f"feat/{checkout.parent.name}",
                sha=head,
                draft=draft,
            )
        with mock.patch.dict(os.environ, self.env, clear=True):
            session = self.host_session()
            pull = session.pull("example/app", 20)
            self.assertEqual(items.conflict_gates(session, pull, self.ws, False), [])

    def test_a_merge_takes_the_base_commit_it_counted_where_another_fetch_moves_the_ref(
        self,
    ) -> None:
        parent, child = self.stacked()
        self.squash(7, parent)
        main = self.on_main("five", "main")
        other = self.scratch()
        later = self.line(other, "three", "later")
        git("push", "-q", "origin", "HEAD:refs/heads/later", cwd=other)
        shim = self.dir / "shim" / "git"
        shim.parent.mkdir()
        # Moves origin/main once the merge has counted its squashes, as another run's fetch would.
        shim.write_text(
            "#!/bin/sh\n"
            f"real={shutil.which('git')}\n"
            'case "$*" in "worktree add"*merge*) '
            f'"$real" -C {shlex.quote(str(self.main))} update-ref refs/remotes/origin/main {later};; esac\n'
            'exec "$real" "$@"\n'
        )
        shim.chmod(0o755)
        self.env = dict(self.env, PATH=f"{shim.parent}:{self.env['PATH']}")
        self.merge("feat/x")
        self.assertEqual(self.head("origin/main", self.main), later)
        self.assertEqual(self.head("HEAD^2", child), main)

    def test_a_replacement_of_a_live_run_stays_while_another_runs(self) -> None:
        parent, _ = self.stacked()
        squash = self.squash(7, parent)
        git("fetch", "-q", "origin", cwd=self.main)
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        held = f"refs/epicycle/squashed/{other.pid}-0/{squash}"
        git("update-ref", held, squash, cwd=self.main)
        with mock.patch.dict(os.environ, self.env, clear=True):
            ws = config.load_workspace(self.ws)
            squashes = worktree.counted_squashes(ws, "app", "feat/x", "origin/main")
            with worktree.replacing(self.main, squashes):
                pass
        self.assertEqual(
            git("for-each-ref", "--format=%(refname)", "refs/epicycle", cwd=self.main), held
        )

    def test_a_finish_refuses_while_only_the_merged_prs_go_unread(self) -> None:
        self.landed_parent("fix: parent\n\nTask: #0.1")
        git("branch", "-qD", "fix/p", cwd=self.bare)
        self.epc("sync", cwd=self.ws, check=False)
        self.epc("task", "start", "app#0.1", "fix/c", cwd=self.ws)
        task = self.ws / ".tasks" / "fix/c" / "app-0.1" / "app"
        self.commit(task, "d.txt")
        self.host.deny(
            "/repos/example/app/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100",
            503,
            "unavailable",
        )
        sections = self.dir / "sections.md"
        sections.write_text("## Delivers\n\n- the child's work\n")
        args = ["app#0.1", "fix/c", "-m", "fix: child", "--file", sections]
        run = self.epc("task", "finish", *args, cwd=self.ws, check=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("the merged PRs of app went unread", run.stderr)
        self.assertIn("again", run.stderr)
        self.assertTrue(task.is_dir())

    def test_a_merge_killed_after_its_replacements_are_written_finishes_when_run_again(
        self,
    ) -> None:
        parent, child = self.stacked()
        self.squash(7, parent)
        self.on_main("parent", "main")
        shim = self.dir / "shim" / "git"
        shim.parent.mkdir()
        # Kills epc's process as git starts the merge under replacements.
        shim.write_text(
            "#!/bin/sh\n"
            'case "$GIT_REPLACE_REF_BASE $*" in "refs/epicycle/"*" merge -q "*) kill -9 $PPID; exit 1;; esac\n'
            f'exec {shutil.which("git")} "$@"\n'
        )
        shim.chmod(0o755)
        path, self.env = self.env, dict(self.env, PATH=f"{shim.parent}:{self.env['PATH']}")
        self.epc("worktree", "merge", "feat/x", cwd=self.ws, check=False)
        self.assertNotEqual(git("for-each-ref", "refs/epicycle", cwd=self.main), "")
        self.env = path
        self.merge("feat/x")
        self.assertEqual(self.lines(child)[0], "main")


class WorktreeCheckTest(WorktreeTestCase):
    KEY = "branch.feat/x.epc-checked"

    def checked(self, merge: str = 'echo "pr $(pwd -P)" >>"$KIT_TEST_LOG"') -> tuple[Path, Path]:
        """Returns (the feature worktree, the primary checkout)."""
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = {"feature": "true", "pr": merge}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        feature = self.ws / "feat/x" / "plain"
        self.commit(feature)
        self.log.unlink(missing_ok=True)
        return feature, self.ws / "main" / "plain"

    def test_epc_worktree_check_feat_x_runs_check_pr_in_its_feature_worktree_and_records_the_head_in_branch_feat_x_epc_checked(
        self,
    ) -> None:
        feature, primary = self.checked()
        out = self.epc("worktree", "check", "feat/x", cwd=self.ws).stdout
        head = self.head("HEAD", feature)
        self.assertEqual(self.log.read_text().splitlines(), [f"pr {feature}"])
        self.assertEqual(self.branch_config(self.KEY, primary), head)
        self.assertIn(f"epc: checked feat/x of plain at {head[:12]}\n", out)

    def test_a_clean_merge_that_changes_the_files_leaves_the_pr_check_to_run_again(self) -> None:
        ws, feature = self.feature()
        self.checking(feature, 'echo ran >>"$KIT_TEST_LOG"')

        def runs() -> int:
            self.epc("worktree", "check", "feat/x", cwd=ws)
            return self.log.read_text().splitlines().count("ran")

        self.assertEqual((runs(), runs()), (1, 1))
        self.push_commit("app")
        self.epc("worktree", "merge", "feat/x", cwd=ws)
        self.assertEqual(runs(), 2)

    def test_epc_worktree_check_runs_again_where_the_checkout_names_no_check_of_its_own(
        self,
    ) -> None:
        feature, _ = self.checked()

        def entry(check: object) -> None:
            data = json.loads((self.ws / "epicycle.json").read_text())
            data["repos"]["plain"].pop("check", None)
            data["repos"]["plain"].update({"check": check} if check else {})
            (self.ws / "epicycle.json").write_text(json.dumps(data))

        entry(None)
        for _ in range(2):
            run = self.epc("worktree", "check", "feat/x", cwd=self.ws)
            self.assertIn("plain holds no check", run.stderr)
        entry({"pr": "exit 3"})
        self.assertIn("exit 3", self.refused("feat/x", cwd=self.ws, action="check"))

    def test_epc_worktree_check_in_a_feature_that_trails_the_adoption_names_the_merge_that_ends_it(
        self,
    ) -> None:
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        primary = self.ws / "main" / "plain"
        (primary / "epicycle.json").write_text(json.dumps({"check": "true"}))
        git("add", "epicycle.json", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: adopt", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD:main", cwd=primary)
        run = self.epc("worktree", "check", "feat/x", cwd=self.ws)
        self.assertIn("run `epc worktree merge feat/x`", run.stderr)
        self.epc("worktree", "merge", "feat/x", cwd=self.ws)
        run = self.epc("worktree", "check", "feat/x", cwd=self.ws)
        self.assertNotIn("holds no", run.stderr)

    def test_epc_worktree_check_records_nothing_where_check_pr_fails(self) -> None:
        feature, primary = self.checked(merge="exit 3")
        stderr = self.refused("feat/x", cwd=self.ws, action="check")
        head = self.head("HEAD", feature)
        self.assertEqual(
            stderr,
            f"epc worktree check: the check `exit 3` failed (exit 3) on {head[:12]} of feat/x in "
            "plain, which stays unchecked; finish a fix task, then run `epc worktree check feat/x` again\n",
        )
        self.assertEqual(self.branch_config(self.KEY, primary), "")

    def test_a_change_during_epc_worktree_check_records_no_pass_and_names_the_path(self) -> None:
        edits = {
            "an edit": "echo edited >>work.txt",
            "a new file": "echo new >new.txt",
            "a staged edit": "echo edited >>work.txt && git add work.txt",
            "a commit": "git -c core.hooksPath=/dev/null commit -q --allow-empty -m 'feat: more'",
        }
        feature, primary = self.checked()
        head, data = self.head("HEAD", feature), json.loads((self.ws / "epicycle.json").read_text())
        for name, edit in edits.items():
            with self.subTest(name):
                data["repos"]["plain"]["check"] = {"pr": edit}
                (self.ws / "epicycle.json").write_text(json.dumps(data))
                stderr = self.refused("feat/x", cwd=self.ws, action="check")
                self.assertEqual(self.branch_config(self.KEY, primary), "")
                changed = {"a new file": "new.txt", "a commit": self.head("HEAD", feature)[:12]}
                self.assertIn(changed.get(name, "work.txt"), stderr)
                self.assertIn("run `epc worktree check feat/x` again", stderr)
                git("reset", "-q", "--hard", head, cwd=feature)
                git("clean", "-qfd", cwd=feature)

    def test_epc_worktree_check_passes_a_config_error_through_unchanged(self) -> None:
        feature, primary = self.checked()
        (feature / "epicycle.json").write_text("[")
        git("add", "epicycle.json", cwd=feature)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "chore: break the config",
            cwd=feature,
        )
        stderr = self.refused("feat/x", cwd=self.ws, action="check")
        self.assertTrue(
            stderr.startswith(f"epc worktree check: cannot read the epicycle.json of {feature}: "),
            stderr,
        )
        self.assertNotIn("stays unchecked", stderr)
        self.assertEqual(self.branch_config(self.KEY, primary), "")

    def test_epc_worktree_check_refuses_an_unreadable_config_before_any_check_runs(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app,lib", cwd=ws)
        ran = self.dir / "ran"
        for name, text in (
            ("app", json.dumps({"check": {"feature": f"touch {ran}"}})),
            ("lib", "["),
        ):
            checkout = ws / "feat/x" / name
            (checkout / "epicycle.json").write_text(text)
            hookless = ("-c", "core.hooksPath=/dev/null")
            git(*hookless, "commit", "-qam", "chore: edit the config", cwd=checkout)
        stderr = self.refused("feat/x", "--repo", "app,lib", cwd=ws, action="check")
        self.assertIn(str(ws / "feat/x" / "lib"), stderr)
        self.assertFalse(ran.exists())

    def test_epc_worktree_check_refuses_a_feature_worktree_off_a_clean_branch_recording_nothing(
        self,
    ) -> None:
        feature, primary = self.checked()

        def refused() -> str:
            return self.refused("feat/x", cwd=self.ws, action="check")

        def kept() -> None:
            self.assertFalse(self.log.exists())
            self.assertEqual(self.branch_config(self.KEY, primary), "")

        with self.subTest("uncommitted changes"):
            (feature / "loose.txt").write_text("loose\n")
            self.assertEqual(
                refused(),
                f"epc worktree check: {feature} holds uncommitted changes; the user moves or "
                "discards the changes: loose.txt\n",
            )
            kept()
        (feature / "loose.txt").unlink()
        with self.subTest("a detached HEAD"):
            git("switch", "-q", "--detach", cwd=feature)
            self.assertIn(f"the feature worktree {feature} is detached; the user runs", refused())
            kept()
        with self.subTest("another branch checked out"):
            git("switch", "-q", "-c", "other", cwd=feature)
            self.assertIn(
                f"{feature} has other checked out in place of feat/x; the user runs", refused()
            )
            kept()


class WorktreeListTest(WorktreeTestCase):
    def list(self, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        result = run(
            sys.executable,
            "-B",
            EPC,
            "worktree",
            "list",
            cwd=cwd or self.ws,
            env=env or self.env,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def task_commit(self, checkout: Path, task: str, name: str) -> None:
        (checkout / name).write_text(f"{name}\n")
        git("add", "-A", cwd=checkout)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            f"feat: add {name}",
            "-m",
            f"Task: {task}",
            cwd=checkout,
        )

    def feature_paths(self, out: str) -> builtins.list[str]:
        paths, heading = [], None
        for line in out.splitlines():
            if not line.startswith(" "):
                heading = line
            elif heading not in ("main", "checkouts in trouble"):
                paths.append(line.split()[0])
        return paths

    def row(self, out: str, path: str) -> str:
        line = next(line for line in out.splitlines() if line.strip().startswith(path + " "))
        return line.strip()[len(path) :].strip()

    def test_epc_worktree_list_shows_a_features_last_finished_task_and_commits_ahead_of_its_config_base(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.task_commit(feature, "#1.1", "one.txt")
        self.task_commit(feature, "#1.2", "two.txt")
        self.commit(feature, "loose.txt")
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        self.epc("worktree", "add", "feat/z", cwd=ws)
        self.task_commit(ws / "feat/y" / "app", "#1.3", "three.txt")
        out = self.list(cwd=ws / "feat/x" / "app")
        self.assertEqual(self.row(out, "main/app"), "main")
        self.assertEqual(
            self.row(out, "feat/x/app"), "task app#1.2: feat: add two.txt, 3 ahead of main"
        )
        self.assertEqual(
            self.row(out, "feat/y/app"), "task app#1.3: feat: add three.txt, 1 ahead of feat/x"
        )
        self.assertEqual(self.row(out, "feat/z/app"), "no task finished, 0 ahead of main")

    def test_epc_worktree_list_names_the_features_own_last_task_after_a_merge_brings_in_anothers(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.task_commit(feature, "#1.1", "one.txt")
        git("checkout", "-q", "--detach", "main", cwd=feature)
        (feature / "other.txt").write_text("other\n")
        git("add", "-A", cwd=feature)
        # The later commit date puts the merged-in commit first in a walk of every parent.
        run(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "feat: add other.txt",
            "-m",
            "Task: #1.7",
            cwd=feature,
            env=dict(self.env, GIT_COMMITTER_DATE="2090-01-01T00:00:00Z"),
        )
        other = git("rev-parse", "HEAD", cwd=feature)
        git("checkout", "-q", "feat/x", cwd=feature)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "Merge other",
            other,
            cwd=feature,
        )
        self.assertEqual(
            self.row(self.list(), "feat/x/app"), "task app#1.1: feat: add one.txt, 3 ahead of main"
        )

    def test_epc_worktree_list_prints_each_feature_without_a_plan_group(self) -> None:
        ws = self.workspace("app")
        for branch in ("feat/b", "feat/a", "feat/c"):
            self.epc("worktree", "add", branch, cwd=ws)
        git("config", "branch.feat/a.epicyclePlan", "plans/01-a.md", cwd=ws / "main" / "app")
        self.assertEqual(
            self.list().splitlines(),
            [
                "main",
                "  main/app    main",
                "feat/a",
                "  feat/a/app  no task finished, 0 ahead of main",
                "feat/b",
                "  feat/b/app  no task finished, 0 ahead of main",
                "feat/c",
                "  feat/c/app  no task finished, 0 ahead of main",
            ],
        )

    def hosted(self, *others: str) -> tuple[HostStub, dict[str, str]]:
        """Returns the host and the list's env."""
        ws, feature = self.feature()
        for branch in others:
            self.epc("worktree", "add", branch, cwd=ws)
        url = "https://github.com/example/app.git"
        git("remote", "set-url", "origin", url, cwd=ws / "main" / "app")
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = url
        (ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        return host, dict(self.env, **host.env())

    def test_epc_worktree_list_shows_the_open_pr_of_a_core_author_on_a_features_row(
        self,
    ) -> None:
        host, env = self.hosted()
        bare = "no task finished, 0 ahead of main"
        with self.subTest(
            "a draft, then ready, then closed, past a merged one and another branch's"
        ):
            host.pull("example/app", 3, "alice", head="feat/x", merged=True)
            host.pull("example/app", 7, "alice", head="feat/x", draft=True)
            host.pull("example/app", 8, "alice", head="feat/other")
            self.assertEqual(
                self.row(self.list(env=env), "feat/x/app"), f"{bare}, PR #7 draft into main"
            )
            host.edit("example/app", 7, draft=False)
            self.assertEqual(
                self.row(self.list(env=env), "feat/x/app"), f"{bare}, PR #7 ready into main"
            )
            host.edit("example/app", 7, state="closed")
            self.assertEqual(self.row(self.list(env=env), "feat/x/app"), bare)
        with self.subTest("the PR into the feature's base, else the newest, reading only open PRs"):
            host.pulls.clear()
            host.requests.clear()
            host.pull("example/app", 7, "alice", head="feat/x", base="feat/old")
            host.pull("example/app", 8, "alice", head="feat/x", base="main")
            host.pull("example/app", 9, "alice", head="feat/x", base="feat/older")
            self.assertEqual(
                self.row(self.list(env=env), "feat/x/app"), f"{bare}, PR #8 ready into main"
            )
            self.assertTrue(
                all("state=open" in path for path in host.requests if "/pulls?" in path),
                host.requests,
            )
            host.edit("example/app", 8, state="closed")
            self.assertEqual(
                self.row(self.list(env=env), "feat/x/app"), f"{bare}, PR #9 ready into feat/older"
            )
        with self.subTest("no PR of an author outside the core trust level"):
            host.pulls.clear()
            host.pull("example/app", 9, "bob", head="feat/x", base="feat/secret-base")
            out = self.list(env=env)
            self.assertEqual(self.row(out, "feat/x/app"), bare)
            self.assertNotIn("feat/secret-base", out)
        with self.subTest("a PR titled Draft as draft"):
            host.pulls.clear()
            host.pull("example/app", 7, "alice", head="feat/x", title="Draft: feat: add x")
            self.assertEqual(
                self.row(self.list(env=env), "feat/x/app"), f"{bare}, PR #7 draft into main"
            )

    def test_epc_worktree_list_reads_each_author_once_across_features(self) -> None:
        host, env = self.hosted("feat/y", "feat/z")
        bare = "no task finished, 0 ahead of main"
        rows = ("feat/x/app", "feat/y/app", "feat/z/app")
        user = host.answers["/user"]

        def reset(*authors: str) -> None:
            host.answers["/user"] = user
            host.pulls.clear()
            host.requests.clear()
            for number, (branch, author) in enumerate(
                zip(("feat/x", "feat/y", "feat/z"), authors), 7
            ):
                host.pull("example/app", number, author, head=branch)

        with self.subTest("one permission read and one user read for an author's PRs"):
            reset("alice", "alice", "alice")
            out = self.list(env=env)
            for number, row in enumerate(rows, 7):
                self.assertIn(f"PR #{number} ready into main", self.row(out, row))
            self.assertEqual(host.permission_requests("example/app", "alice"), 1)
            self.assertEqual(host.requests.count("/user"), 1, host.requests)
        with self.subTest("a malformed user read leaves the PRs out, read once per author"):
            reset("alice", "alice", "bob")
            for answer in ([], {"login": 7}, None):
                with self.subTest(answer=answer):
                    host.answers["/user"] = answer
                    host.requests.clear()
                    out = self.list(env=env)
                    for row in rows:
                        self.assertEqual(self.row(out, row), bare)
                    self.assertEqual(host.requests.count("/user"), 2, host.requests)
        with self.subTest("a refused permission read leaves that author's PRs out, read once"):
            reset("bob", "bob", "bob")
            host.deny("/repos/example/app/collaborators/bob/permission")
            out = self.list(env=env)
            for row in rows:
                self.assertEqual(self.row(out, row), bare)
            self.assertEqual(host.permission_requests("example/app", "bob"), 1)

    def test_epc_worktree_list_prints_each_row_whatever_the_host_answers(self) -> None:
        host, env = self.hosted()
        bare = "no task finished, 0 ahead of main"
        permission = "/repos/example/app/collaborators/alice/permission"

        def reset() -> None:
            host.answers.pop(permission, None)
            host.deny("/user", None)
            host.down(False)
            host.pulls.clear()
            host.pull("example/app", 7, "alice", head="feat/x")

        with self.subTest("a malformed permission read leaves the PR out"):
            reset()
            for answer in ([], ["odd"], None):
                with self.subTest(answer=answer):
                    host.answers[permission] = answer
                    self.assertEqual(self.row(self.list(env=env), "feat/x/app"), bare)
        with self.subTest("a writer's PR stays when the token's user read fails"):
            reset()
            host.permission("example/app", "alice", "write")
            host.deny("/user", 500)
            self.assertEqual(
                self.row(self.list(env=env), "feat/x/app"), f"{bare}, PR #7 ready into main"
            )
        with self.subTest("a PR with a malformed author login is left out"):
            reset()
            host.pulls["example/app"][7]["user"]["login"] = 7
            self.assertEqual(self.row(self.list(env=env), "feat/x/app"), bare)
        with self.subTest("a host that is down leaves the PR out"):
            reset()
            host.down()
            self.assertEqual(self.row(self.list(env=env), "feat/x/app"), bare)
        with self.subTest("no token reaching the host leaves the PR out"):
            reset()
            path = self.dir / "path"
            path.mkdir()
            real = shutil.which("git", path=ENV.get("PATH"))
            assert real is not None
            os.symlink(real, path / "git")
            tokenless = {name: value for name, value in env.items() if name != "GH_TOKEN"}
            self.assertEqual(
                self.row(self.list(env=dict(tokenless, PATH=str(path))), "feat/x/app"), bare
            )

    def test_epc_worktree_list_shows_each_repo_of_a_several_repo_feature_and_marks_its_peers(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        self.epc("worktree", "add", "feat/x", "--repo", "app,docs", cwd=ws)
        self.task_commit(ws / "feat/x" / "docs", "#1.1", "one.txt")
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        out = self.list()
        self.assertEqual(self.row(out, "feat/x/app"), "no task finished, 0 ahead of main")
        self.assertEqual(
            self.row(out, "feat/x/docs"), "task docs#1.1: feat: add one.txt, 1 ahead of main"
        )
        self.assertEqual(self.row(out, "feat/x/lib"), "peer")
        for repo in ("lib", "docs"):
            self.assertEqual(self.row(out, f".tasks/feat/x/app-1.2/{repo}"), "peer")
        for repo in ("app", "lib", "docs"):
            self.assertEqual(self.row(out, f"main/{repo}"), "main")
        paths = self.feature_paths(out)
        self.assertEqual(
            paths,
            [
                "feat/x/app",
                "feat/x/docs",
                "feat/x/lib",
                ".tasks/feat/x/app-1.2/app",
                ".tasks/feat/x/app-1.2/lib",
                ".tasks/feat/x/app-1.2/docs",
            ],
        )

    def test_epc_worktree_list_lists_a_features_open_task_folders_and_leaves_out_worktrees_outside_the_layout(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        primary = ws / "main" / "app"
        git("branch", "feat/y", cwd=primary)
        for branch, target in (
            ("feat/elsewhere", self.dir / "elsewhere"),
            ("feat/stray", ws / "odd" / "place"),
            ("feat/other", ws / "feat/y" / "app"),
        ):
            git(
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "-q",
                "-b",
                branch,
                target,
                cwd=primary,
            )
        out = self.list()
        self.assertEqual(
            self.row(out, ".tasks/feat/x/app-1.1/app"), "task/feat/x/app-1.1, 1 ahead of feat/x"
        )
        self.assertIn("\nfeat/x\n", out)
        for name in ("elsewhere", "stray", "odd"):
            self.assertNotIn(name, out)
        self.assertEqual(out.splitlines()[-2], "checkouts in trouble")
        self.assertEqual(
            self.row(out, "feat/y"),
            "feat/y/app holds feat/other, of another folder; run `epc convert --worktrees`",
        )

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen signs the commit")
    def test_epc_worktree_list_shows_no_task_for_a_signed_commit_under_log_show_signature(
        self,
    ) -> None:
        ws, feature = self.feature()
        key = self.dir / "key"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "git", "-f", key, cwd=self.dir)
        signers = self.dir / "signers"
        signers.write_text(f"git {(self.dir / 'key.pub').read_text()}")
        primary = ws / "main" / "app"
        for key_name, value in (
            ("gpg.format", "ssh"),
            ("user.signingkey", str(key)),
            ("gpg.ssh.allowedSignersFile", str(signers)),
            ("log.showSignature", "true"),
        ):
            git("config", key_name, value, cwd=primary)
        (feature / "signed.txt").write_text("signed\n")
        git("add", "-A", cwd=feature)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qS",
            "-m",
            "feat: add signed.txt",
            cwd=feature,
        )
        self.assertIn("Good", git("log", "-1", "--format=%s", cwd=feature))
        self.assertEqual(self.row(self.list(), "feat/x/app"), "no task finished, 1 ahead of main")

    def test_epc_worktree_list_and_epc_sync_leave_out_a_worktree_under_another_repos_name(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/q",
            ws / "feat/q" / "lib",
            cwd=ws / "main" / "app",
        )
        out = self.list()
        self.assertEqual(self.row(out, "feat/x/app"), "no task finished, 0 ahead of main")
        self.assertNotIn("feat/q", out)
        result = self.epc("sync", cwd=ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.epc("repo", "add", self.remote("docs"), cwd=ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((ws / "feat/x" / "docs" / ".git").is_file())

    def test_epc_worktree_list_counts_a_feature_against_the_default_branch_once_its_base_is_gone(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        self.task_commit(ws / "feat/y" / "app", "#1.3", "three.txt")
        primary = ws / "main" / "app"
        git("worktree", "remove", feature, cwd=primary)
        git("branch", "-D", "feat/x", cwd=primary)
        self.assertEqual(
            self.row(self.list(), "feat/y/app"),
            "task app#1.3: feat: add three.txt, 1 ahead of main",
        )

    def test_epc_worktree_list_lists_an_open_task_folder_whose_feature_has_no_folder(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        git("worktree", "remove", ws / "feat/x" / "app", cwd=primary)
        out = self.list()
        self.assertIn("\nfeat/x\n  .tasks/feat/x/app-1.1/app", out)
        self.assertEqual(
            self.row(out, ".tasks/feat/x/app-1.1/app"), "task/feat/x/app-1.1, 0 ahead of feat/x"
        )

        self.epc("worktree", "add", "feat/y", cwd=ws)
        self.epc("task", "start", "app#1.2", "feat/y", cwd=ws)
        shutil.rmtree(ws / "feat/y")
        out = self.list()
        self.assertIn("\nfeat/y\n  .tasks/feat/y/app-1.2/app", out)

        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/other",
            ws / "feat/z" / "app",
            cwd=primary,
        )
        git("branch", "feat/z", cwd=primary)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "task/feat/z/app-1.1",
            ws / ".tasks" / "feat/z" / "app-1.1" / "app",
            "feat/z",
            cwd=primary,
        )
        out = self.list()
        self.assertIn("  feat/z  ", out)
        self.assertEqual(self.row(out, ".tasks/feat/z/app-1.1/app"), "task/feat/z/app-1.1")
        lines = out.splitlines()
        self.assertEqual(
            lines[lines.index("checkouts in trouble") + 2].split()[0], ".tasks/feat/z/app-1.1/app"
        )
        git("switch", "-q", "-c", "feat/zzz", cwd=ws / ".tasks" / "feat/z" / "app-1.1" / "app")
        self.assertEqual(
            self.row(self.list(), ".tasks/feat/z/app-1.1/app"),
            "holds feat/zzz, of another task folder",
        )

    def test_epc_worktree_list_and_epc_sync_skip_a_top_level_link_to_a_folder_outside_the_workspace(
        self,
    ) -> None:
        ws, feature = self.feature()
        (self.dir / "linked" / "app").mkdir(parents=True)
        os.symlink(self.dir / "linked", ws / "linked")
        out = self.list()
        self.assertEqual(self.row(out, "feat/x/app"), "no task finished, 0 ahead of main")
        self.assertNotIn("linked", out)
        result = self.epc("sync", cwd=ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_epc_worktree_list_lists_apart_a_task_worktree_holding_another_branch_and_marks_a_detached_feature(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        git("switch", "-q", "-c", "feat/zzz", cwd=checkout)
        git("switch", "-q", "--detach", cwd=feature)
        out = self.list()
        self.assertEqual(self.row(out, "feat/x/app"), "detached, no task finished, 0 ahead of main")
        self.assertEqual(
            self.row(out, ".tasks/feat/x/app-1.1/app"),
            "holds feat/zzz in place of task/feat/x/app-1.1",
        )
        lines = out.splitlines()
        self.assertLess(
            lines.index("checkouts in trouble"),
            next(i for i, line in enumerate(lines) if ".tasks/feat/x/app-1.1/app" in line),
        )

        git("switch", "-q", "--detach", cwd=checkout)
        self.assertEqual(
            self.row(self.list(), ".tasks/feat/x/app-1.1/app"), "detached, 1 ahead of feat/x"
        )

    def test_epc_worktree_list_sorts_tasks_by_their_numeric_parts_and_aligns_the_fields_across_sections(
        self,
    ) -> None:
        ws, feature = self.feature()
        for task in ("1.10", "1.9", "5.10", "5.9"):
            self.epc("task", "start", f"app#{task}", "feat/x", cwd=ws)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "task/feat/x/stray",
            ws / ".tasks" / "feat/x" / "stray" / "app",
            "feat/x",
            cwd=ws / "main" / "app",
        )
        out = self.list()
        self.assertNotIn("checkouts in trouble", out)
        paths = self.feature_paths(out)
        self.assertEqual(
            paths,
            ["feat/x/app"]
            + [f".tasks/feat/x/app-{task}/app" for task in ("1.9", "1.10", "5.9", "5.10")]
            + [".tasks/feat/x/stray/app"],
        )
        self.assertEqual(out.splitlines()[0], "main")
        rows = [
            line for line in out.splitlines() if line.startswith("  ") and len(line.split()) > 1
        ]
        widths = set()
        for line in rows:
            found = re.match(r"\s*\S+\s+", line)
            assert found is not None
            widths.add(len(found.group()))
        self.assertEqual(widths, {len("  .tasks/feat/x/app-5.10/app  ")})

    def test_epc_worktree_list_and_epc_sync_tell_feat_a_b_from_feat_a_b_by_their_folders(
        self,
    ) -> None:
        ws = self.workspace("app")
        for branch in ("feat/a-b", "feat/a/b"):
            self.epc("worktree", "add", branch, cwd=ws)
        out = self.list()
        self.assertNotIn("checkouts in trouble", out)
        self.assertIn("\nfeat/a-b\n  feat/a-b/app ", out)
        self.assertIn("\nfeat/a/b\n  feat/a/b/app ", out)
        synced = self.epc("sync", cwd=ws).stdout
        for branch in ("feat/a-b", "feat/a/b"):
            self.assertIn(f"epc: kept {ws / branch}: {branch} of app ", synced)

    def test_epc_worktree_list_lists_a_task_folder_whose_feature_branch_is_gone_under_checkouts_in_trouble(
        self,
    ) -> None:
        ws, feature, checkout = self.task()
        primary = ws / "main" / "app"

        def trouble() -> list[str]:
            lines = self.list().splitlines()
            return lines[lines.index("checkouts in trouble") + 1 :]

        git("branch", "-m", "feat/x", "feat/renamed", cwd=feature)
        rows = trouble()
        folder, reason = rows[0].split(None, 1)
        self.assertEqual(folder, "feat/x")
        self.assertIn("feat/x/app holds feat/renamed", reason)
        self.assertEqual(rows[1].split(), [".tasks/feat/x/app-1.1/app", "task/feat/x/app-1.1"])

        git("switch", "-q", "--detach", cwd=feature)
        git("branch", "-D", "feat/renamed", cwd=primary)
        rows = trouble()
        folder, reason = rows[0].split(None, 1)
        self.assertEqual(folder, "feat/x")
        self.assertIn("no local branch feat/x", reason)
        self.assertEqual(rows[1].split(), [".tasks/feat/x/app-1.1/app", "task/feat/x/app-1.1"])

        git("worktree", "remove", feature, cwd=primary)
        rows = trouble()
        folder, reason = rows[0].split(None, 1)
        self.assertEqual(folder, "feat/x")
        self.assertIn("no local branch feat/x", reason)
        self.assertEqual(rows[1].split(), [".tasks/feat/x/app-1.1/app", "task/feat/x/app-1.1"])

        git("switch", "-q", "--detach", cwd=checkout)
        rows = trouble()
        folder, reason = rows[0].split(None, 1)
        self.assertEqual(folder, "feat/x")
        self.assertIn("no local branch feat/x", reason)
        self.assertEqual(rows[1].split(), [".tasks/feat/x/app-1.1/app", "detached"])

    def test_epc_worktree_list_leaves_out_a_feature_heading_with_no_rows(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        git("worktree", "remove", ws / "feat/x" / "app", cwd=primary)
        git("switch", "-q", "feat/x", cwd=ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        out = self.list()
        self.assertNotIn("feat/x", out.splitlines())
        self.assertEqual(
            self.row(out, ".tasks/feat/x/app-1.1/app"),
            "holds feat/x in place of task/feat/x/app-1.1",
        )


class SyncTest(WorktreeTestCase):
    def sync(self, cwd: Path | None = None, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.epc("sync", cwd=cwd or self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def push(self, checkout: Path, branch: str) -> None:
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "push",
            "-q",
            "-u",
            "origin",
            f"HEAD:refs/heads/{branch}",
            cwd=checkout,
        )

    def merge_on_remote(self, name: str, branch: str, into: str = "main") -> None:
        scratch = Path(tempfile.mkdtemp(dir=self.dir)) / name
        run("git", "clone", "-q", self.dir / f"{name}.git", scratch, cwd=self.dir)
        git("checkout", "-q", into, cwd=scratch)
        git("merge", "-q", "--no-ff", "-m", f"Merge {branch}", f"origin/{branch}", cwd=scratch)
        git("push", "-q", "origin", into, cwd=scratch)

    def merged_feature(self, branch: str = "feat/x", repo: str = "app", *args: str) -> Path:
        self.epc("worktree", "add", branch, "--repo", repo, *args, cwd=self.ws)
        feature = self.ws / branch / repo
        self.commit(feature, f"{branch.replace('/', '-')}.txt")
        self.push(feature, branch)
        self.merge_on_remote(repo, branch)
        return feature

    def listed(self, primary: Path) -> list[str]:
        return [
            line[len("worktree ") :]
            for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines()
            if line.startswith("worktree ")
        ]

    def test_the_steps_for_a_primary_checkout_on_a_work_branch_move_the_branch_to_its_folder_with_its_work(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        primary, feature = ws / "main" / "lib", ws / "feat/x" / "lib"
        git("switch", "-q", "-c", "feat/x", cwd=primary)
        self.commit(primary)
        self.push(primary, "feat/x")
        pushed = self.head("HEAD", primary)
        git("reset", "-q", "--hard", "HEAD^", cwd=primary)
        (primary / "wip.txt").write_text("wip\n")
        lines = self.sync().stdout.splitlines()
        # A work branch tracking its own name is fast-forwarded.
        self.assertEqual(self.head("HEAD", primary), pushed)
        steps = next(line for line in lines if line.startswith(f"epc: {primary} "))
        for value in ("feat/x", "the user"):
            self.assertIn(value, steps)
        steps = steps.removeprefix("epc: ")
        self.assertIn(steps, self.refused("feat/x", "--repo", "lib", cwd=ws))
        git("add", "-A", cwd=primary)
        git("commit", "-qm", "feat: wip", cwd=primary)
        head = self.head("HEAD", primary)
        for command in re.findall("`([^`]+)`", steps):
            program, *args = shlex.split(command)
            if program == "git":
                git(*args, cwd=ws)
            else:
                self.epc(*args, cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual((feature / "wip.txt").read_text(), "wip\n")

    def test_epc_sync_gives_a_work_branch_without_origin_head_its_steps_and_no_upstream_advice(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        switch = f"`git -C {primary} switch main`"
        git("remote", "set-head", "origin", "-d", cwd=primary)
        git("config", "remote.origin.followRemoteHEAD", "never", cwd=primary)
        git("switch", "-q", "-c", "feat/x", cwd=primary)
        result = self.sync()
        self.assertIn(switch, result.stdout)
        self.assertNotIn("set-upstream-to", result.stdout + result.stderr)
        git("branch", "-q", "--set-upstream-to", "origin/main", cwd=primary)
        self.push_commit("app")
        head = self.head("HEAD", primary)
        self.assertIn(switch, self.sync().stdout)
        self.assertEqual(self.head("HEAD", primary), head)

    def test_epc_sync_gives_no_steps_for_a_branch_that_takes_no_folder(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("push", "-q", "origin", "main:master", cwd=primary)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master", cwd=primary)
        self.assertNotIn("epc worktree add main", self.sync().stdout)

    def test_epc_sync_names_a_dirty_feature_folder_beside_its_open_task(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        (ws / "feat/x" / "app" / "draft.txt").write_text("draft\n")
        out = self.sync().stdout
        self.assertIn(f"epc: kept {ws / 'feat/x'}: ", out)
        self.assertIn(f"{ws / 'feat/x' / 'app'} holds uncommitted changes", out)

    def test_epc_sync_names_the_changes_of_a_task_worktree_whose_branch_is_gone(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        git("switch", "-q", "--detach", cwd=checkout)
        git("branch", "-q", "-D", "task/feat/x/app-1.1", cwd=checkout)
        (checkout / "draft.txt").write_text("draft\n")
        self.assertIn(f"{checkout} holds uncommitted changes", self.sync().stdout)

    def test_reading_the_work_without_a_fetch_asks_origin_nothing(self) -> None:
        ws = self.workspace("app")
        git("remote", "set-head", "origin", "-d", cwd=ws / "main" / "app")
        with mock.patch.object(sync, "ls_remote", side_effect=AssertionError):
            sync.work(config.load_workspace(ws), fetching=False)

    def test_epc_sync_names_a_task_worktree_git_cannot_read_and_goes_on(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        for task in ("app#1.1", "app#1.2"):
            self.epc("task", "start", task, "feat/x", cwd=ws)
        broken = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        (self.admin_of(broken) / "index").write_text("broken")
        result = self.sync(ok=False)
        self.assertIn(f"app#1.1 in {broken} went unread", result.stderr)
        self.assertIn("\napp#1.2 in progress: ", result.stdout)

    def test_epc_sync_fast_forwards_the_default_branch_under_a_stale_origin_head(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master", cwd=primary)
        commit = self.push_commit("app")
        self.sync()
        self.assertEqual(self.head("HEAD", primary), commit)

    def test_epc_sync_clones_a_repo_the_config_lists_and_the_disk_lacks(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        remote = self.remote("lib")
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["lib"] = {"remotes": {"origin": str(remote)}}
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.log.unlink()
        out = self.sync().stdout
        primary = ws / "main" / "lib"
        self.assertIn(f"epc: cloned {remote} into {primary}", out)
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertIn(f"setup {primary}", self.log.read_text().splitlines())
        self.assertEqual(
            (primary / ".git" / "hooks" / "pre-commit").read_text(), hooks.shim("pre-commit")
        )
        peer = ws / "feat/x" / "lib"
        self.assertEqual(self.head("HEAD", peer), self.head("origin/main", primary))
        self.assertTrue((ws / ".claude").is_dir())

    def test_epc_sync_adds_a_remote_the_config_lists_and_reports_one_whose_url_differs(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        upstream = self.remote("upstream", own_config=False)
        git("remote", "add", "mirror", "https://example.invalid/mirror.git", cwd=primary)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"].update(
            upstream=str(upstream), mirror="https://example.invalid/other.git"
        )
        (ws / "epicycle.json").write_text(json.dumps(data))
        out = self.sync().stdout
        self.assertEqual(git("remote", "get-url", "upstream", cwd=primary), str(upstream))
        self.assertIn(f"epc: added the remote upstream {upstream} to {primary}", out)
        self.assertEqual(
            git("remote", "get-url", "mirror", cwd=primary), "https://example.invalid/mirror.git"
        )
        self.assertIn(
            f"epc: the remote mirror of {primary} names https://example.invalid/mirror.git, and the "
            "workspace's epicycle.json https://example.invalid/other.git; kept both",
            out,
        )

    def test_epc_sync_keeps_a_remote_whose_url_differs_in_its_user_part_and_prints_nothing_of_it(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary, bare = ws / "main" / "app", "https://example.invalid/mirror.git"
        held = "https://alice:s3cret@example.invalid/mirror.git"
        git("remote", "add", "mirror", held, cwd=primary)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["mirror"] = bare
        (ws / "epicycle.json").write_text(json.dumps(data))
        result = self.sync()
        self.assertNotIn("mirror", result.stdout + result.stderr)
        self.assertEqual(git("config", "remote.mirror.url", cwd=primary), held)

    def gh_resolved(self, primary: Path) -> list[str]:
        return run(
            "git",
            "config",
            "--get-regexp",
            r"^remote\..*\.gh-resolved$",
            cwd=primary,
            env=self.env,
            check=False,
        ).stdout.splitlines()

    def test_epc_sync_sets_remote_origin_gh_resolved_where_a_checkout_gained_a_second_remote(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.assertEqual(self.gh_resolved(primary), [])
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = str(self.remote("upstream", own_config=False))
        (ws / "epicycle.json").write_text(json.dumps(data))
        out = self.sync().stdout
        self.assertEqual(self.gh_resolved(primary), ["remote.origin.gh-resolved base"])
        self.assertIn(f"epc: made origin gh's default repo in {primary}", out)

    def test_epc_sync_leaves_a_gh_resolved_another_remote_holds(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git(
            "remote", "add", "upstream", str(self.remote("upstream", own_config=False)), cwd=primary
        )
        git("config", "remote.upstream.gh-resolved", "base", cwd=primary)
        self.sync()
        self.assertEqual(self.gh_resolved(primary), ["remote.upstream.gh-resolved base"])

    def test_epc_sync_reports_a_checkout_the_config_omits_and_leaves_it_in_place(self) -> None:
        ws = self.workspace("app")
        stray = ws / "main" / "stray"
        run("git", "clone", "-q", self.remote("stray"), stray, cwd=self.dir)
        before = git("rev-parse", "HEAD", cwd=stray)
        out = self.sync().stdout
        self.assertIn(
            f"epc: {stray} is a checkout the workspace's epicycle.json omits; kept the checkout",
            out,
        )
        self.assertEqual(git("rev-parse", "HEAD", cwd=stray), before)
        self.assertNotIn("stray", json.loads((ws / "epicycle.json").read_text())["repos"])

    def test_epc_sync_fast_forwards_the_primary_checkout_and_removes_the_folders_of_merged_features(
        self,
    ) -> None:
        ws = self.workspace("app")
        feature = self.merged_feature()
        out = self.sync().stdout
        primary = ws / "main" / "app"
        self.assertEqual(self.head("HEAD", primary), self.head("origin/main", primary))
        self.assertTrue((primary / "feat-x.txt").is_file())
        self.assertIn(f"epc: removed {feature} and its branch feat/x", out)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(git("branch", "--format=%(refname:short)", cwd=primary), "main")

    def test_epc_sync_removes_a_taken_feature_once_its_pr_merged(self) -> None:
        ws = self.workspace("app")
        self.push_commit("app", "feat/x")
        self.epc("worktree", "add", "feat/x", "--take", cwd=ws)
        self.merge_on_remote("app", "feat/x")
        out = self.sync().stdout
        self.assertIn(f"epc: removed {ws / 'feat/x' / 'app'} and its branch feat/x", out)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_sync_removes_a_merged_feature_whose_tasks_finished_by_a_push_before_the_local_move(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        self.epc("task", "finish", "app#1.1", "feat/x", "-m", "feat: land the work", cwd=ws)
        self.merge_on_remote("app", "feat/x")
        out = self.sync().stdout
        self.assertIn(f"epc: removed {ws / 'feat/x' / 'app'} and its branch feat/x", out)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_sync_keeps_the_folder_of_an_unmerged_feature_stacked_on_a_merged_one(self) -> None:
        ws = self.workspace("app")
        self.merged_feature()
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        child = ws / "feat/y" / "app"
        self.commit(child)
        out = self.sync().stdout
        self.assertFalse((ws / "feat/x").exists())
        self.assertIn(
            f"epc: kept {ws / 'feat/y'}: feat/y of app holds commits outside origin/main", out
        )
        self.assertEqual(git("branch", "--show-current", cwd=child), "feat/y")

    def test_epc_sync_keeps_a_fresh_feature_whose_branch_has_no_commits(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.push_commit("app")
        out = self.sync().stdout
        self.assertIn(
            f"epc: kept {ws / 'feat/x'}: feat/x of app sits at its start commit: a fresh feature stays",
            out,
        )
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "feat/x")

    def test_epc_sync_keeps_a_fresh_feature_fast_forwarded_to_its_base(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        feature = ws / "feat/x" / "app"
        tip = self.push_commit("app")
        git("fetch", "-q", "origin", cwd=feature)
        git("merge", "-q", "--ff-only", "origin/main", cwd=feature)
        self.assertEqual(self.head("HEAD", feature), tip)
        out = self.sync().stdout
        self.assertIn(
            f"epc: kept {ws / 'feat/x'}: feat/x of app tracks no branch of origin: a fresh feature stays; "
            "run `git push -u origin feat/x`, or run `epc worktree remove feat/x`",
            out,
        )
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_sync_adds_the_default_peers_a_feature_folder_lacks(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        primary = ws / "main" / "lib"
        peer, task_peer = ws / "feat/x" / "lib", ws / ".tasks" / "feat/x" / "app-1.1" / "lib"
        for target in (task_peer, peer):
            git("worktree", "unlock", target, cwd=primary)
            git("worktree", "remove", target, cwd=primary)
        self.log.unlink()
        out = self.sync().stdout
        self.assertIn(f"epc: added the peer {peer} at origin/main", out)
        self.assertEqual(self.head("HEAD", peer), self.head("origin/main", primary))
        self.assertEqual(self.head("HEAD", task_peer), self.head("HEAD", peer))
        self.assertTrue((self.admin_of(peer) / "locked").is_file())
        self.assertEqual(self.log.read_text().splitlines(), [f"setup {peer}", f"setup {task_peer}"])

    def moved_by_hand(self) -> tuple[Path, Path, Path]:
        """(primary, the folder git records, the folder mv left) of a feature worktree of feat/x
        holding an uncommitted file."""
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        recorded, moved = ws / "feat/x" / "app", ws / "elsewhere"
        (recorded / "draft.txt").write_text("draft\n")
        recorded.rename(moved)
        return ws / "main" / "app", recorded, moved

    def test_epc_sync_and_doctor_name_a_worktree_moved_with_mv_and_git_worktree_repair(
        self,
    ) -> None:
        primary, recorded, moved = self.moved_by_hand()
        records = git("worktree", "list", "--porcelain", cwd=primary)
        synced = self.sync().stdout
        doctor = self.epc("doctor", cwd=primary.parents[1], check=False)
        self.assertNotEqual(doctor.returncode, 0)
        for out in (synced, doctor.stdout + doctor.stderr):
            line = next(line for line in out.splitlines() if str(recorded) in line)
            self.assertIn(f"git -C {primary} worktree repair", line)
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=primary), records)
        self.assertEqual((moved / "draft.txt").read_text(), "draft\n")

    def test_epc_sync_keeps_the_record_and_branch_of_a_merged_features_worktree_moved_with_mv(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app,lib", cwd=ws)
        for repo in ("app", "lib"):
            feature = ws / "feat/x" / repo
            self.commit(feature)
            self.push(feature, "feat/x")
            self.merge_on_remote(repo, "feat/x")
        recorded, moved = ws / "feat/x" / "app", ws / "elsewhere"
        (recorded / "draft.txt").write_text("draft\n")
        git("add", "draft.txt", cwd=recorded)
        recorded.rename(moved)
        run = self.sync()
        self.assertEqual((run.stdout + run.stderr).count("whose folder is gone"), 1, run.stdout)
        self.assertIn(f"epc: kept {ws / 'feat/x'}: ", run.stdout)
        self.assertIn("feat/x", self.branches(ws))
        git("worktree", "repair", moved, cwd=ws / "main" / "app")
        self.assertEqual(git("status", "--porcelain", cwd=moved), "A  draft.txt")

    def test_epc_worktree_remove_which_epc_sync_names_removes_a_merged_feature_deleted_by_hand(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app,lib", cwd=ws)
        for repo in ("app", "lib"):
            feature = ws / "feat/x" / repo
            self.commit(feature)
            self.push(feature, "feat/x")
            self.merge_on_remote(repo, "feat/x")
        shutil.rmtree(ws / "feat/x" / "app")
        self.assertIn("if it was deleted, run `epc worktree remove feat/x`", self.sync().stdout)
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        for repo in ("app", "lib"):
            with self.subTest(repo=repo):
                heads = git("for-each-ref", "refs/heads/feat", cwd=ws / "main" / repo)
                self.assertEqual(heads, "")
        self.assertFalse((ws / "feat").exists())

    def test_epc_sync_and_doctor_pass_over_a_deleted_worktree_the_user_locked_and_the_command_worktree_add_prints_removes_it(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        primary, checkout = ws / "main" / "app", ws / "feat/x" / "app"
        git("worktree", "lock", str(checkout), cwd=primary)
        shutil.rmtree(checkout)
        doctor = self.epc("doctor", cwd=ws, check=False)
        for out in (self.sync().stdout, doctor.stdout + doctor.stderr):
            self.assertNotIn(str(checkout), out)
        line = self.refused("feat/x", cwd=ws)
        command = line.split("if it was deleted, run `")[1].split("`")[0]
        subprocess.run(shlex.split(command), cwd=ws, env=self.env, check=True)
        self.assertNotIn(str(checkout), git("worktree", "list", "--porcelain", cwd=primary))

    def test_epc_sync_fills_the_peers_beside_a_deleted_feature_worktree_and_names_it_once(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "doc")
        self.epc("worktree", "add", "feat/x", "--repo", "app,lib", cwd=ws)
        for repo in ("lib", "doc"):
            shutil.rmtree(ws / "feat/x" / repo)
        run = self.sync()
        self.assertEqual((run.stdout + run.stderr).count("whose folder is gone"), 1, run.stderr)
        self.assertFalse((ws / "feat/x" / "lib").exists())
        self.assertTrue((ws / "feat/x" / "doc" / ".git").is_file())

    def test_epc_worktree_add_of_a_branch_whose_worktree_folder_is_gone_refuses_naming_repair(
        self,
    ) -> None:
        primary, recorded, _ = self.moved_by_hand()
        records = git("worktree", "list", "--porcelain", cwd=primary)
        stderr = self.refused("feat/x", cwd=primary.parents[1])
        self.assertIn(str(recorded), stderr)
        self.assertIn(f"git -C {primary} worktree repair", stderr)
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=primary), records)

    def test_epc_worktree_add_refuses_a_folder_git_records_for_another_branchs_gone_worktree(
        self,
    ) -> None:
        primary, recorded, moved = self.moved_by_hand()
        ws = primary.parents[1]
        git("branch", "-m", "feat/x", "feat/y", cwd=primary)
        stderr = self.refused("feat/x", cwd=ws)
        self.assertIn(str(recorded), stderr)
        self.assertIn(f"git -C {primary} worktree repair", stderr)
        self.assertEqual(self.branches(ws), ["feat/y", "main"])

    def refill(self) -> Path:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        peer, task_peer = ws / "feat/x" / "lib", ws / ".tasks" / "feat/x" / "app-1.1" / "lib"
        for target in (task_peer, peer):
            shutil.rmtree(target)
        out = self.sync().stdout
        self.assertIn(f"epc: added the peer {peer} at origin/main", out)
        self.assertIn(f"epc: added the peer {task_peer} at the HEAD of {peer}", out)
        self.assertNotIn("worktree remove", out)
        for target in (peer, task_peer):
            with self.subTest(peer=target):
                admin = self.admin_of(target)
                self.assertEqual((admin / "locked").read_text().strip(), "epicycle peer")
                self.assertEqual(git("rev-parse", "--absolute-git-dir", cwd=target), str(admin))
        return admin

    def test_epc_sync_refills_a_peer_whose_folder_was_deleted_by_hand(self) -> None:
        self.refill()

    def test_epc_sync_refills_a_peer_whose_folder_was_deleted_by_hand_where_git_links_worktrees_by_relative_paths(
        self,
    ) -> None:
        self.env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="worktree.useRelativePaths",
            GIT_CONFIG_VALUE_0="true",
        )
        admin = self.refill()
        if Path((admin / "gitdir").read_text().strip()).is_absolute():
            self.skipTest("this git lacks relative worktree links")

    def test_epc_sync_reports_a_checkout_whose_epicycle_json_the_kit_refuses_and_runs_the_rest(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        feature = self.merged_feature()
        primary = ws / "main" / "app"
        (feature / "epicycle.json").write_text("{")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "feat: break the config",
            cwd=feature,
        )
        self.push(feature, "feat/x")
        self.merge_on_remote("app", "feat/x")
        result = self.sync(ok=False)
        stderr = result.stderr
        self.assertIn(f"cannot run checkout.teardown in {feature}: ", stderr)
        self.assertIn(f"cannot run checkout.prune in {primary}: ", stderr)
        self.assertIn(f"epc: removed the peer {ws / 'feat/x' / 'lib'}", result.stdout)
        self.assertFalse((ws / "feat/x" / "lib").exists())
        self.assertTrue(feature.is_dir())

    def test_epc_sync_keeps_a_task_branch_with_work_whose_worktree_was_removed_by_hand(
        self,
    ) -> None:
        self.workspace("app")
        self.merged_feature()
        self.epc("task", "start", "app#1.1", "feat/x", cwd=self.ws)
        checkout = self.ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.commit(checkout)
        primary = self.ws / "main" / "app"
        git("worktree", "remove", "-f", "-f", checkout, cwd=primary)
        self.assertTrue(checkout.parent.exists())
        self.assertIn("task app#1.1 of app is unfinished", self.sync().stdout)
        self.assertIn("task/feat/x/app-1.1", self.branches(self.ws))

    def test_epc_sync_keeps_a_merged_feature_whose_branch_has_no_start_commit(self) -> None:
        ws = self.workspace("app")
        feature = self.merged_feature()
        git("config", "--unset", "branch.feat/x.epicycleStart", cwd=ws / "main" / "app")
        out = self.sync().stdout
        self.assertIn(f"epc: kept {ws / 'feat/x'}: feat/x of app holds no start commit", out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_sync_keeps_a_fresh_feature_stacked_on_a_merged_base_whose_remote_branch_is_deleted(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.merged_feature()
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "push",
            "-q",
            self.dir / "app.git",
            "--delete",
            "feat/x",
            cwd=ws / "main" / "app",
        )
        out = self.sync().stdout
        self.assertFalse((ws / "feat/x").exists())
        self.assertIn(f"epc: kept {ws / 'feat/y'}: feat/y of app sits at its start commit", out)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/y" / "app"), "feat/y")

    def test_epc_sync_keeps_a_feature_folder_whose_worktree_holds_another_folders_branch(
        self,
    ) -> None:
        ws = self.workspace("app")
        feature = self.merged_feature()
        git("switch", "-q", "-c", "feat/z", cwd=feature)
        out = self.sync().stdout
        kept = next(line for line in out.splitlines() if f"kept {ws / 'feat/x'}:" in line)
        self.assertIn(f"{feature} holds feat/z", kept)
        self.assertIn("`epc convert --worktrees`", kept)
        self.assertTrue(feature.is_dir())

    def test_epc_sync_adds_no_peer_where_the_repos_worktree_sits_in_another_folder(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
        elsewhere = ws / "odd" / "app"
        elsewhere.parent.mkdir()
        git("worktree", "move", ws / "feat/x" / "app", elsewhere, cwd=ws / "main" / "app")
        self.sync()
        self.assertFalse((ws / "feat/x" / "app").exists())
        self.epc("convert", "--worktrees", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "feat/x")

    def test_epc_sync_reports_once_a_folder_whose_branch_the_repo_lacks(self) -> None:
        ws, feature = self.feature()
        git("switch", "-q", "--detach", cwd=feature)
        git("branch", "-q", "-D", "feat/x", cwd=feature)
        out = self.sync().stdout
        self.assertEqual(out.count(f"epc: kept {ws / 'feat/x'}"), 1, out)
        self.assertIn("no local branch feat/x", out)
        self.assertTrue(feature.is_dir())

    def test_epc_sync_keeps_every_version_folder_while_a_checkouts_config_fails_to_read(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        (ws / "feat/x" / "app" / "epicycle.json").write_text("{")
        (ws / ".epicycle" / "v0.10.0").mkdir()
        self.assertIn("kept every version folder", self.sync(ok=False).stderr)
        self.assertTrue((ws / ".epicycle" / "v0.10.0").is_dir())

    def test_epc_sync_keeps_a_several_repo_feature_while_one_of_its_branches_is_unmerged(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.merged_feature("feat/x", "app", "--repo", "lib")
        self.commit(ws / "feat/x" / "lib")
        out = self.sync().stdout
        self.assertIn("feat/x of lib holds commits outside origin/main", out)
        for repo in ("app", "lib"):
            with self.subTest(repo=repo):
                self.assertEqual(
                    git("branch", "--show-current", cwd=ws / "feat/x" / repo), "feat/x"
                )

    def test_epc_sync_removes_a_merged_features_locked_peers(self) -> None:
        ws = self.workspace("app", "lib")
        self.merged_feature()
        out = self.sync().stdout
        self.assertIn(f"epc: removed the peer {ws / 'feat/x' / 'lib'}", out)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.listed(ws / "main" / "lib"), [str(ws / "main" / "lib")])

    def test_epc_sync_removes_a_stacked_feature_merged_into_its_bases_branch(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        parent = ws / "feat/x" / "app"
        self.commit(parent, "parent.txt")
        self.push(parent, "feat/x")
        self.epc("worktree", "add", "feat/y", "--base", "feat/x", cwd=ws)
        self.commit(ws / "feat/y" / "app", "child.txt")
        self.push(ws / "feat/y" / "app", "feat/y")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "Merge feat/y",
            "feat/y",
            cwd=parent,
        )
        self.push(parent, "feat/x")
        out = self.sync().stdout
        self.assertFalse((ws / "feat/y").exists())
        self.assertIn(
            f"epc: kept {ws / 'feat/x'}: feat/x of app holds commits outside origin/main", out
        )

    def test_epc_sync_keeps_a_worktree_outside_the_layout_merged_branch_included(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        places = {"feat/o": ws / "odd" / "place" / "app", "feat/p": self.outside / "elsewhere"}
        for branch, place in places.items():
            git(
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "-q",
                "-b",
                branch,
                place,
                cwd=primary,
            )
            self.commit(place, f"{place.name}.txt")
            self.push(place, branch)
            self.merge_on_remote("app", branch)
        self.sync()
        for branch, place in places.items():
            with self.subTest(branch=branch):
                self.assertEqual(git("branch", "--show-current", cwd=place), branch)

    def test_epc_sync_keeps_a_merged_worktree_with_uncommitted_changes(self) -> None:
        ws = self.workspace("app")
        feature = self.merged_feature()
        (feature / "draft.txt").write_text("draft\n")
        out = self.sync().stdout
        self.assertIn(f"epc: kept {ws / 'feat/x'}: {feature} holds uncommitted changes", out)
        self.assertTrue((feature / "draft.txt").is_file())

    def test_epc_sync_keeps_the_primary_checkouts_uncommitted_changes_and_reports_a_conflicting_fast_forward(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        before = self.head("HEAD", primary)
        self.push_commit("app")
        (primary / "draft.txt").write_text("draft\n")
        (primary / "more.txt").write_text("mine\n")
        stderr = self.sync(ok=False).stderr
        self.assertIn(f"epc sync: cannot fast-forward {primary} to origin/main", stderr)
        self.assertEqual(self.head("HEAD", primary), before)
        self.assertEqual((primary / "more.txt").read_text(), "mine\n")
        (primary / "more.txt").unlink()
        self.sync()
        self.assertEqual(self.head("HEAD", primary), self.head("origin/main", primary))
        self.assertEqual((primary / "draft.txt").read_text(), "draft\n")

    def test_epc_sync_moves_a_clean_peer_to_origins_default_branch(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        peer = ws / "feat/x" / "lib"
        tip = self.push_commit("lib")
        out = self.sync().stdout
        self.assertIn(f"epc: moved the peer {peer} to origin/main", out)
        self.assertEqual(self.head("HEAD", peer), tip)
        self.assertEqual(git("branch", "--show-current", cwd=peer), "")
        self.assertTrue((self.admin_of(peer) / "locked").is_file())

    def test_epc_sync_without_a_remote_removes_worktrees_merged_into_the_local_branch(self) -> None:
        ws = self.workspace("app")
        self.epc("worktree", "add", "feat/x", cwd=ws)
        self.commit(ws / "feat/x" / "app")
        primary = ws / "main" / "app"
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "Merge feat/x",
            "feat/x",
            cwd=primary,
        )
        git("remote", "remove", "origin", cwd=primary)
        result = self.sync(ok=False)
        self.assertIn("the removals run against the local refs", result.stderr)
        self.assertFalse((ws / "feat/x").exists())
        self.assertIn(
            f"epc: added the remote origin {self.dir / 'app.git'} to {primary}", result.stdout
        )
        self.assertEqual(
            self.head("origin/main", primary), git("rev-parse", "main", cwd=self.dir / "app.git")
        )

    def test_epc_sync_deletes_a_version_folder_no_checkout_and_not_the_workspace_pins(self) -> None:
        ws = self.workspace("app")
        (ws / ".epicycle" / "v0.10.0").mkdir()
        out = self.sync().stdout
        self.assertIn(f"epc: deleted {ws / '.epicycle' / 'v0.10.0'}", out)
        self.assertEqual(sorted(p.name for p in (ws / ".epicycle").iterdir()), ["v0.9.0"])

    def test_a_version_folder_whose_deletion_fails_halfway_holds_no_bin_epc(self) -> None:
        ws = self.workspace("app")
        unused = ws / ".epicycle" / "v0.10.0"
        shutil.copytree(ws / ".epicycle" / "v0.9.0", unused)
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(shutil, "rmtree", side_effect=PermissionError("denied")),
        ):
            (failed,) = sync.delete_unused_versions(layout.read_workspace(ws))
        self.assertIn(str(unused), failed)
        self.assertTrue((unused / "lib").is_dir())
        self.assertFalse((unused / "bin" / "epc").exists())

    def test_epc_sync_waits_for_the_workspaces_holder_and_keeps_the_pin_folder_and_repo_it_left(
        self,
    ) -> None:
        ws = self.workspace("app")
        path, versions = ws / "epicycle.json", ws / ".epicycle"

        def holder() -> None:
            shutil.copytree(versions / "v0.9.0", versions / "v0.10.0")
            data = json.loads(path.read_text())
            data.update(version="v0.10.0", commit=COMMITS["v0.10.0"])
            data["repos"]["web"] = {"remotes": {"origin": "https://example.invalid/web.git"}}
            path.write_text(json.dumps(data))

        synced = overtaken(("sync",), self.env, ws, "workspace", str(ws), holder)
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertEqual(sorted(os.listdir(versions)), ["v0.10.0", "v0.9.0"])
        self.assertIn("@main/web/AGENTS.md", (ws / "AGENTS.md").read_text().splitlines())

    @unittest.skipIf(os.geteuid() == 0, "root writes any file")
    def test_epc_sync_names_a_read_only_file_of_the_harness_with_its_fix_and_goes_on(self) -> None:
        ws = self.workspace("app")
        agents, unused = ws / "AGENTS.md", ws / ".epicycle" / "v0.10.0"
        agents.write_text("mine\n")
        agents.chmod(0o444)
        unused.mkdir()
        self.assertIn(f"`chmod u+w {agents}`", self.sync(ok=False).stderr)
        self.assertEqual(agents.read_text(), "mine\n")
        self.assertFalse(unused.exists())

    def test_epc_sync_keeps_a_version_folder_a_task_worktree_or_a_peer_alone_pins_and_the_one_the_workspace_pins(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.commit(ws / "feat/x" / "app")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        for checkout, version in (
            (ws / ".tasks" / "feat/x" / "app-1.1" / "app", "v0.10.0"),
            (ws / "feat/x" / "lib", "v0.11.0"),
        ):
            data = json.loads((checkout / "epicycle.json").read_text())
            (checkout / "epicycle.json").write_text(json.dumps(dict(data, version=version)))
            (ws / ".epicycle" / version).mkdir()
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        self.sync()
        self.assertEqual(
            sorted(p.name for p in (ws / ".epicycle").iterdir()), ["v0.10.0", "v0.11.0", "v0.9.0"]
        )

    def test_epc_sync_runs_each_repos_prune_in_its_primary_checkout_after_the_removals(
        self,
    ) -> None:
        prune = 'echo "prune $(pwd -P) $(ls ..)" >>"$KIT_TEST_LOG"'
        self.epc("clone", self.remote("app", prune=prune), "--dir", "ws", cwd=self.outside)
        feature = self.merged_feature()
        self.log.unlink()
        self.sync()
        self.assertEqual(
            self.log.read_text().splitlines(),
            [f"teardown {feature}", f"prune {self.ws / 'main' / 'app'} app"],
        )

    def test_epc_sync_prints_the_output_of_a_repos_prune_on_stderr(self) -> None:
        line = "docs/site: run `x`"
        app = self.remote("app", prune=f"echo '{line}'")
        self.epc("clone", app, "--dir", "ws", cwd=self.outside)
        result = self.sync()
        self.assertNotIn(line, result.stdout)
        self.assertIn(line, result.stderr.splitlines())

    def moved(self) -> Path:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        moved = self.outside / "moved"
        ws.rename(moved)
        return moved

    def test_epc_sync_repairs_every_worktree_of_a_workspace_moved_to_another_folder(self) -> None:
        ws = self.moved()
        self.sync(cwd=ws)
        for repo in ("app", "lib"):
            places = [
                ws / "main" / repo,
                ws / "feat/x" / repo,
                ws / ".tasks" / "feat/x" / "app-1.1" / repo,
            ]
            with self.subTest(repo=repo):
                self.assertEqual(sorted(self.listed(ws / "main" / repo)), sorted(map(str, places)))
                for place in places:
                    self.assertEqual(git("rev-parse", "--show-toplevel", cwd=place), str(place))

    def test_epc_doctor_fix_repairs_a_moved_workspaces_worktrees_and_keeps_uncommitted_files(
        self,
    ) -> None:
        ws = self.moved()
        draft = ws / "feat/x" / "app" / "draft.txt"
        draft.write_text("draft\n")
        self.epc("doctor", "--fix", cwd=ws)
        for place in (ws / "feat/x" / "app", ws / ".tasks" / "feat/x" / "app-1.1" / "app"):
            self.assertIn(str(place), self.listed(ws / "main" / "app"))
            self.assertEqual(git("rev-parse", "--show-toplevel", cwd=place), str(place))
        self.assertEqual(draft.read_text(), "draft\n")

    def test_epc_sync_refuses_a_stale_record_of_another_repos_worktree_until_it_is_deleted(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        add = ("-c", "core.hooksPath=/dev/null", "worktree", "add", "-q", "--detach")
        for case, folder in (("inside", ws / "scratch"), ("outside", self.outside / "scratch")):
            with self.subTest(case=case):
                # The record's name differs from its folder's.
                first = self.outside / case / "scratch"
                git(*add, first, cwd=ws / "main" / "lib")
                git(*add, folder, cwd=ws / "main" / "lib")
                record = self.admin_of(folder)
                shutil.rmtree(folder)
                git("worktree", "remove", first, cwd=ws / "main" / "lib")
                git(*add, folder, cwd=ws / "main" / "app")
                held = (folder / ".git").read_text()
                stderr = self.sync(ok=False).stderr
                repair = f"`git -C {ws / 'main' / 'lib'} worktree repair <its new folder>`"
                for named in (folder, ws / "main" / "app", record, repair):
                    self.assertIn(str(named), stderr)
                self.assertEqual((folder / ".git").read_text(), held)
                shutil.rmtree(record)
                self.sync()
                git("worktree", "remove", folder, cwd=ws / "main" / "app")

    def test_epc_sync_and_doctor_name_both_workspaces_holding_a_worktree_folder_and_change_neither(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "app", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        primary = ws / "main" / "app"
        places = [ws / "feat/x" / "app", ws / ".tasks" / "feat/x" / "app-1.1" / "app"]
        copy = self.outside / "copy"
        shutil.copytree(ws, copy, symlinks=True)
        shutil.rmtree(copy / "feat/x" / "app")
        self.push_commit("lib")
        git("fetch", "-q", "origin", cwd=ws / "main" / "lib")
        peer = ws / "feat/x" / "lib"
        held = git("rev-parse", "HEAD", cwd=peer)
        links = [(place / ".git").read_text() for place in places]
        records = git("worktree", "list", "--porcelain", cwd=primary)
        copied = copy / "main" / "app"
        kept = git("worktree", "list", "--porcelain", cwd=copied)
        for command in (("doctor",), ("doctor", "--fix"), ("sync",)):
            with self.subTest(command=command):
                result = self.epc(*command, cwd=copy, check=False)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                for named in (copied, primary, "`epc clone <url> --dir <folder>`"):
                    self.assertIn(str(named), result.stderr)
                self.assertEqual(git("rev-parse", "HEAD", cwd=peer), held)
                self.assertEqual(git("status", "--porcelain", cwd=peer), "")
                self.assertEqual([(place / ".git").read_text() for place in places], links)
                self.assertEqual(git("worktree", "list", "--porcelain", cwd=primary), records)
                self.assertEqual(git("worktree", "list", "--porcelain", cwd=copied), kept)

    def test_epc_doctor_fix_names_a_record_whose_folder_is_gone_keeps_it_and_exits_1(
        self,
    ) -> None:
        primary, recorded, moved = self.moved_by_hand()
        records = git("worktree", "list", "--porcelain", cwd=primary)
        result = self.epc("doctor", "--fix", cwd=primary.parents[1], check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        line = next(line for line in result.stderr.splitlines() if str(recorded) in line)
        self.assertIn(f"git -C {primary} worktree repair", line)
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=primary), records)
        self.assertEqual((moved / "draft.txt").read_text(), "draft\n")

    def test_epc_doctor_fix_fetches_nothing_and_keeps_a_merged_features_folder(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        feature = self.merged_feature()
        git("fetch", "-q", "origin", cwd=primary)
        self.push_commit("app")
        refs = git("for-each-ref", cwd=primary)
        self.epc("doctor", "--fix", cwd=ws)
        self.assertTrue(feature.is_dir())
        self.assertEqual(git("for-each-ref", cwd=primary), refs)

    def test_epc_doctor_in_a_moved_workspace_names_epc_sync(self) -> None:
        ws = self.moved()
        stderr = self.epc("doctor", cwd=ws, check=False).stderr
        self.assertIn(
            f"main/app: git records the linked worktree {ws / 'feat/x' / 'app'} at "
            f"{self.ws / 'feat/x' / 'app'}, outside the workspace, as after a move of the workspace; "
            "run `epc sync`",
            stderr,
        )
        self.sync(cwd=ws)
        self.assertNotIn("run `epc sync`", self.epc("doctor", cwd=ws, check=False).stderr)

    def test_epc_doctor_names_no_moved_workspace_for_a_linked_worktree_outside_it(self) -> None:
        ws = self.workspace("app")
        git(
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/p",
            self.outside / "elsewhere",
            cwd=ws / "main" / "app",
        )
        result = self.epc("doctor", cwd=ws, check=False)
        self.assertNotIn("run `epc sync`", result.stdout + result.stderr)


class AgentCommitTest(HostCase):
    BOT = "agents[bot] <4100+agents[bot]@users.noreply.github.com>"
    USER = "t <t@example.invalid>"
    SSH = "git@github.com:owner/repo.git"

    @classmethod
    def setUpClass(cls) -> None:
        cls.keys = Path(tempfile.mkdtemp(prefix="epicycle-keys."))
        subprocess.run(
            ["openssl", "genrsa", "-out", str(cls.keys / "app.pem"), "2048"],
            check=True,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.keys)

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary, self.remote = self.ws / "main" / "repo", self.ws / ".remotes" / "repo.git"
        host_git("remote", "set-url", "origin", self.SSH, cwd=self.primary)
        self.host.git_remote(REPO, self.remote)
        self.feature_issue()
        self.fetch = (f"url.{self.remote}.insteadOf", self.SSH)
        self.proxy = [("http.proxy", self.host.url), (f"http.{self.host.url}/.proxy", "")]
        self.pushes_to = f"{self.host.git_url}/owner/repo.git"
        self.git_env = self.configs(self.fetch, *self.proxy)
        self.tunnels = []
        self.addCleanup(lambda: self.assertEqual(self.host.connects, self.tunnels))

    @staticmethod
    def configs(*entries: tuple[str, str]) -> dict[str, str]:
        """Only the stub is exempt from proxies."""
        env = {
            "GIT_CONFIG_COUNT": str(len(entries)),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        for index, (key, value) in enumerate(entries):
            env.update({f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value})
        return env

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return super().epc(
            *args,
            ok=ok,
            env={"EPICYCLE_GITHUB_GIT": self.host.git_url, **self.git_env, **(env or {})},
        )

    def script(self, name: str, text: str) -> Path:
        path = self.ws / ".scratch" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{text}")
        path.chmod(0o755)
        return path

    def app(self, installed: tuple[str, ...] = (REPO,), expires: int = 3600) -> None:
        folder = Path(self.host.env()["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(parents=True, exist_ok=True)
        key = folder / "app.pem"
        shutil.copy(self.keys / "app.pem", key)
        key.chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        self.host.app(installed=list(installed), expires=expires)
        orchestrator(self.ws)

    def user_config(self, text: str) -> Path:
        user = self.ws / ".scratch" / "gitconfig"
        user.parent.mkdir(exist_ok=True)
        user.write_text(Path(HOST_ENV["GIT_CONFIG_GLOBAL"]).read_text() + text)
        return user

    def finish(
        self, ok: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.epc(
            "task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first", ok=ok, env=env
        )

    def idents(self, rev: str) -> list[str]:
        return host_git(
            "log", "-1", "--format=%an <%ae>%n%cn <%ce>", rev, cwd=self.primary
        ).splitlines()

    def pushed(self) -> str | None:
        """Returns None where the bare remote lacks the branch."""
        run = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "refs/heads/feat/x"],
            cwd=self.remote,
            capture_output=True,
            text=True,
            env=HOST_ENV,
        )
        return run.stdout.strip() or None

    def git_log(self) -> tuple[str, Path]:
        """Returns (its PATH, the file)."""
        folder, log = Path(tempfile.mkdtemp(dir=self.ws)), self.ws / "git-arguments.log"
        (folder / "git").write_text(
            f'#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg"; done >>"{log}"\n'
            f'exec {shutil.which("git")} "$@"\n'
        )
        (folder / "git").chmod(0o755)
        return f"{folder}{os.pathsep}{HOST_ENV['PATH']}", log

    def moved_main(self, name: str = "more.txt") -> tuple[str, str]:
        """Returns (feat/x's head, main's head)."""
        self.epc("worktree", "add", "feat/x")
        head = self.commit(self.ws / "feat/x" / "repo", "feat: feature work", name="feature.txt")
        source = self.ws / ".remotes" / "repo-source"
        (source / name).write_text("main\n")
        host_git("add", "-A", cwd=source)
        host_git("commit", "-qm", "feat: more", cwd=source)
        host_git("push", "-q", str(self.remote), "main", cwd=source)
        return head, host_git("rev-parse", "HEAD", cwd=source)

    def test_epc_task_finish_of_an_agent_pushes_as_the_bot_and_keeps_its_token_to_the_push(
        self,
    ) -> None:
        self.app()
        self.task()
        path, log = self.git_log()
        run = self.finish(env={"PATH": path})
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        with self.subTest("the bot authors the commit and the user commits it"):
            self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        with self.subTest("a github.com origin is pushed through its https URL"):
            self.assertEqual(self.pushed(), head)
            self.assertIn(
                "/git/owner/repo.git/git-receive-pack",
                [path for method, path, _ in self.host.git_requests if method == "POST"],
            )
            self.assertEqual(
                host_git("rev-parse", "refs/remotes/origin/feat/x", cwd=self.primary), head
            )
            self.assertEqual(
                host_git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=self.primary),
                "origin/feat/x",
            )
        with self.subTest("the token reaches the push only through a credential helper"):
            token = self.host.minted[-1]
            pushes = [auth for method, path, auth in self.host.git_requests if method == "POST"]
            self.assertEqual(
                pushes, ["Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()]
            )
            self.assertIn(self.pushes_to, log.read_text().splitlines())
            self.assertNotIn(token, log.read_text())
            self.assertNotIn(token, " ".join(path for _, path, _ in self.host.git_requests))
            self.assertNotIn(token, (self.primary / ".git" / "config").read_text())
            self.assertNotIn(token, run.stdout + run.stderr)
        with self.subTest("the origin's configured URLs stay"):
            self.assertEqual(
                host_git("config", "--get-all", "remote.origin.url", cwd=self.primary), self.SSH
            )
            self.assertEqual(
                subprocess.run(
                    ["git", "config", "--get-all", "remote.origin.pushurl"],
                    cwd=self.primary,
                    env=HOST_ENV,
                ).returncode,
                1,
            )

    def test_epc_worktree_merge_commits_with_the_agents_bot_as_author_and_the_user_as_committer(
        self,
    ) -> None:
        self.app()
        head, main = self.moved_main()
        self.epc("worktree", "merge", "feat/x")
        self.assertEqual(
            host_git("rev-list", "--parents", "-n", "1", "feat/x", cwd=self.primary).split()[1:],
            [head, main],
        )
        self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_worktree_merge_continue_pushes_an_agents_merge_with_bot_as_author_and_user_as_committer(
        self,
    ) -> None:
        self.app()
        head, main = self.moved_main(name="feature.txt")
        self.assertIn(
            "conflicts in feature.txt", self.epc("worktree", "merge", "feat/x", ok=False).stderr
        )
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        (checkout / "feature.txt").write_text("both\n")
        host_git("add", "-A", cwd=checkout)
        host_git("commit", "-q", "--no-edit", cwd=checkout)
        self.epc("worktree", "merge", "--continue", "feat/x")
        self.assertEqual(
            host_git("rev-list", "--parents", "-n", "1", "feat/x", cwd=self.primary).split()[1:],
            [head, main],
        )
        self.assertEqual(
            host_git("log", "-1", "--format=%s", "feat/x", cwd=self.primary),
            "Merge branch 'main' into feat/x",
        )
        self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_epcs_push_reads_the_prs_of_its_feature_in_its_last_request(self) -> None:
        self.app()
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\n! grep -q refs/heads/feat/x\n")
        hook.chmod(0o755)
        self.task()
        self.host.pull(REPO, 10, "alice", head="feat/x", draft=True)
        pulls = f"/repos/{REPO}/pulls?state=all&head=owner%3Afeat%2Fx&per_page=100"
        self.finish(ok=False)
        self.assertEqual(self.host.requests[-2:], [f"/repos/{REPO}/issues/18", pulls])
        self.epc("worktree", "remove", "repo#18.1", ok=None)
        self.moved_main()
        self.assertIn("pre-receive", self.epc("worktree", "merge", "feat/x", ok=False).stderr)
        self.assertEqual(self.host.requests[-1], pulls)

    def checked(self, step: str) -> Path:
        cache = agent_cache({**HOST_ENV, **self.host.env()}) / "1.owner.repo.json"
        held = self.ws / ".scratch" / "held.json"
        check = self.script(
            "check", step.format(cache=shlex.quote(str(cache)), held=shlex.quote(str(held)))
        )
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["check"] = shlex.quote(str(check))
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        return held

    def pushed_after(self, held: Path) -> None:
        auths = [auth for method, _, auth in self.host.git_requests if method == "POST"]
        self.assertEqual(len(auths), 1, auths)
        user, _, token = base64.b64decode(auths[0].removeprefix("Basic ")).decode().partition(":")
        self.assertEqual(user, "x-access-token")
        self.assertIn(token, self.host.minted)
        checked = json.loads(held.read_text())["token"]
        self.assertGreater(self.host.minted.index(token), self.host.minted.index(checked))
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_task_finish_pushes_with_a_token_read_after_its_check(self) -> None:
        self.app()
        self.task()
        held = self.checked("mv {cache} {held}\n")
        self.finish()
        self.pushed_after(held)

    def test_epc_task_finish_whose_cached_token_expires_during_its_check_pushes_with_a_renewed_token(
        self,
    ) -> None:
        self.app(expires=worktree.agent.RENEW + 2)
        self.task()
        held = self.checked("sleep 3\ncp {cache} {held}\n")
        self.finish()
        self.pushed_after(held)

    def test_epc_task_finish_whose_app_token_goes_unread_at_its_push_names_fixing_it_and_finishing_again(
        self,
    ) -> None:
        self.app()
        self.task()
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        config = Path(self.host.env()["XDG_CONFIG_HOME"]) / "epicycle" / "agent.json"
        self.checked(f"mv {{cache}} {{held}}\nrm {shlex.quote(str(config))}\n")
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("the app's token for the push went unread: ", run.stderr)
        self.assertTrue(
            run.stderr.endswith(
                "; feat/x and the task stay as they were: fix the failure, then run "
                "`epc task finish repo#18.1 feat/x -m <message>` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())

    def test_epc_worktree_merge_whose_app_token_goes_unread_at_its_push_names_fixing_it_and_continuing(
        self,
    ) -> None:
        self.app()
        head, _ = self.moved_main()
        config = Path(self.host.env()["XDG_CONFIG_HOME"]) / "epicycle" / "agent.json"
        setup = self.script("setup", f"rm {shlex.quote(str(config))}\n")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {"setup": shlex.quote(str(setup))}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        run = self.epc("worktree", "merge", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(unannounced(run.stderr)), 1, run.stderr)
        self.assertIn("the app's token for the push went unread: ", run.stderr)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        self.assertTrue(
            run.stderr.endswith(
                f"; feat/x and the merge in {checkout} stay as they were: fix the failure, "
                "then run `epc worktree merge --continue feat/x` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())
        self.assertTrue(checkout.is_dir())

    def test_epc_task_finish_whose_config_breaks_mid_check_names_the_fix(self) -> None:
        self.app()
        self.task()
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        self.checked(f"printf '{{{{nope' >{shlex.quote(str(self.ws / 'epicycle.json'))}\n")
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("the app's token for the push went unread: ", run.stderr)
        self.assertTrue(
            run.stderr.endswith(
                "; feat/x and the task stay as they were: fix the failure, then run "
                "`epc task finish repo#18.1 feat/x -m <message>` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())

    def refused_push(
        self, checkout: Path, head: str, rule: str, shown: str
    ) -> subprocess.CompletedProcess[str]:
        """Finishes the task under the user's rule; asserts the refusal left all as it was."""
        user = self.user_config(rule)
        ssh = self.script("ssh", f'echo "$@" >>"{self.ws / ".scratch" / "ssh.log"}"\nexit 1\n')
        run = self.finish(
            ok=False, env={"GIT_CONFIG_GLOBAL": str(user), "GIT_SSH_COMMAND": str(ssh)}
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(
            f"git's {shown} rewrites epc's push to {self.pushes_to}; remove that rule", run.stderr
        )
        self.assertTrue(
            run.stderr.endswith(
                "; feat/x and the task stay as they were: fix the failure, then run "
                "`epc task finish repo#18.1 feat/x -m <message>` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(
            host_git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1"
        )
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertFalse((self.ws / ".scratch" / "ssh.log").exists())
        return run

    def test_epcs_push_refuses_each_users_rule_rewriting_the_full_entry_url(self) -> None:
        self.app()
        checkout = self.task()
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        with self.subTest("an http target, naming the rule"):
            self.refused_push(
                checkout,
                head,
                f'[url "http://127.0.0.1:9/o/r.git"]\n\tpushInsteadOf = {self.pushes_to}\n',
                "url.http://127.0.0.1:9/o/r.git.pushInsteadOf",
            )
        with self.subTest("an ssh target, naming the rule"):
            self.refused_push(
                checkout,
                head,
                f'[url "ssh://git@github.com/owner/repo.git"]\n\tpushInsteadOf = {self.pushes_to}\n',
                "url.ssh://git@github.com/owner/repo.git.pushInsteadOf",
            )
        with self.subTest("a target with credentials, named without them"):
            rule = f'[url "https://user:usertoken@git.example.invalid/o/r.git"]\n\tpushInsteadOf = {self.pushes_to}\n'
            run = self.refused_push(
                checkout,
                head,
                rule,
                "url.https://<credentials>@git.example.invalid/o/r.git.pushInsteadOf",
            )
            self.assertNotIn("usertoken", run.stdout + run.stderr)

    def pushed_past(self, rule: str) -> subprocess.CompletedProcess[str]:
        self.app()
        self.task()
        user = self.user_config(rule)
        ssh = self.script("ssh", f'echo "$@" >>"{self.ws / ".scratch" / "ssh.log"}"\nexit 1\n')
        run = self.finish(env={"GIT_CONFIG_GLOBAL": str(user), "GIT_SSH_COMMAND": str(ssh)})
        token = base64.b64encode(f"x-access-token:{self.host.minted[-1]}".encode()).decode()
        self.assertEqual(
            [auth for method, _, auth in self.host.git_requests if method == "POST"],
            [f"Basic {token}"],
        )
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))
        self.assertFalse((self.ws / ".scratch" / "ssh.log").exists())
        return run

    def test_epc_task_finish_pushes_over_https_where_the_users_config_rewrites_github_com_to_ssh(
        self,
    ) -> None:
        self.pushed_past(f'[url "git@github.com:"]\n\tpushInsteadOf = {self.host.git_url}/\n')

    def test_epcs_push_carries_the_apps_token_past_a_users_https_insteadof_rewrite_holding_credentials(
        self,
    ) -> None:
        rule = f'[url "https://user:usertoken@git.example.invalid/"]\n\tinsteadOf = {self.host.git_url}/\n'
        run = self.pushed_past(rule)
        self.assertNotIn("usertoken", run.stdout + run.stderr)

    def test_epcs_push_carries_the_apps_token_past_a_users_insteadof_rule_naming_the_full_entry_url(
        self,
    ) -> None:
        self.pushed_past(f'[url "http://127.0.0.1:9/o/r.git"]\n\tinsteadOf = {self.pushes_to}\n')

    def test_epcs_push_gives_the_apps_token_to_the_github_host_alone_another_host_getting_no_password(
        self,
    ) -> None:
        self.app()
        self.task()
        stub = urllib.parse.urlsplit(self.host.git_url)
        asks = [(stub.scheme, stub.netloc), ("https", "other.example")]
        logs = [self.ws / ".scratch" / f"credential-{index}.log" for index in range(len(asks))]
        fills = "".join(
            f"printf 'protocol={scheme}\\nhost={host}\\n\\n' | {shutil.which('git')} credential fill "
            f'>"{log}" 2>/dev/null\n'
            for (scheme, host), log in zip(asks, logs)
        )
        folder = self.script(
            "git", f'case " $* " in *" push "*)\n{fills};;\nesac\nexec {shutil.which("git")} "$@"\n'
        ).parent
        self.finish(env={"PATH": f"{folder}{os.pathsep}{HOST_ENV['PATH']}"})
        self.assertIn(f"password={self.host.minted[-1]}", logs[0].read_text().splitlines())
        self.assertNotIn("password=", logs[1].read_text())
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_epcs_push_of_a_checkout_whose_origin_is_an_ssh_host_alias_carries_the_apps_token_to_the_workspace_entrys_github_url(
        self,
    ) -> None:
        alias = "github-agents:owner/repo.git"
        host_git("remote", "set-url", "origin", alias, cwd=self.primary)
        self.fetch = (f"url.{self.remote}.insteadOf", alias)
        self.git_env = self.configs(self.fetch, *self.proxy)
        self.app()
        self.task()
        self.finish()
        token = self.host.minted[-1]
        pushes = [auth for method, path, auth in self.host.git_requests if method == "POST"]
        self.assertEqual(
            pushes, ["Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()]
        )
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))
        self.assertEqual(
            host_git("config", "--get-all", "remote.origin.url", cwd=self.primary), alias
        )

    def test_a_finish_in_a_repo_the_installation_leaves_out_keeps_the_task_naming_install_page_and_rerun(
        self,
    ) -> None:
        checkout = self.task()
        self.app(installed=())
        self.host.writes.clear()
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(
            "install the app at https://github.com/apps/agents/installations/new", run.stderr
        )
        self.assertIn("then run `epc task finish repo#18.1 feat/x -m <message>` again", run.stderr)
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(
            host_git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1"
        )
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.git_requests, [])

    def test_a_finish_whose_bot_cannot_be_read_refuses_before_building_its_commit(self) -> None:
        self.task()
        self.app()
        self.host.deny("/users/agents%5Bbot%5D", 503, "unavailable")
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                "epc task finish: the agents' bot, the commit's author, went unread: the host gave no user agents[bot]: "
                "503 unavailable; run `epc task finish repo#18.1 feat/x -m <message>` again once it reads"
            ],
        )
        self.assertNotIn("git commit", run.stdout)
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        checkout = self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo"
        self.assertEqual(
            host_git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout), "task/feat/x/repo-18.1"
        )

    def test_a_finish_whose_app_the_host_lacks_refuses_in_the_line_naming_the_app_and_epc_agent_setup(
        self,
    ) -> None:
        self.task()
        self.app()
        for path in ("/app", "/repos/owner/repo/installation"):
            self.host.deny(path, 404, "Integration not found")
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        self.host.writes.clear()
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertRegex(
            run.stderr,
            r"^epc task finish: the host has no agents' app 1, the app in .*; correct its "
            r"app and key, or the user deletes the file and runs `epc agent setup`$",
        )
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(self.host.writes, [])

    def test_epcs_push_empties_a_users_extra_headers_of_the_url_it_reaches(self) -> None:
        self.app()
        self.task()
        user = base64.b64encode(b"user:usertoken").decode()
        config = self.user_config(
            f'[http "{self.host.git_url}/"]\n\textraHeader = Authorization: Basic {user}\n'
        )
        self.finish(env={"GIT_CONFIG_GLOBAL": str(config)})
        token = base64.b64encode(f"x-access-token:{self.host.minted[-1]}".encode()).decode()
        self.assertEqual(
            [auth for method, _, auth in self.host.git_requests if method == "POST"],
            [f"Basic {token}"],
        )
        self.assertNotIn(f"Basic {user}", [auth for _, _, auth in self.host.git_requests])
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_a_merge_whose_mint_fails_refuses_before_its_merge_naming_its_rerun(self) -> None:
        self.app(expires=60)
        self.task()
        self.finish()
        source = self.ws / ".remotes" / "repo-source"
        (source / "more.txt").write_text("main\n")
        host_git("add", "-A", cwd=source)
        host_git("commit", "-qm", "feat: more", cwd=source)
        host_git("push", "-q", str(self.remote), "main", cwd=source)
        del self.host.server.posts["/app/installations/100/access_tokens"]
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        run = self.epc("worktree", "merge", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("the host minted no token for owner/repo", run.stderr)
        self.assertIn("then run `epc worktree merge feat/x --repo repo` again", run.stderr)
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_a_merge_whose_push_fails_keeps_its_task_worktree_and_epc_worktree_merge_continue_pushes_it(
        self,
    ) -> None:
        self.app()
        head, _ = self.moved_main()
        self.tunnels = ["github.com:443"]
        run = self.epc(
            "worktree",
            "merge",
            "feat/x",
            ok=False,
            env={"EPICYCLE_GITHUB_GIT": "https://github.com"},
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(
            " stay as they were: once origin takes the push, run `epc worktree merge --continue feat/x` again",
            run.stderr,
        )
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "merge" / "repo").is_dir())
        self.epc("worktree", "merge", "--continue", "feat/x")
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))
        self.assertFalse((self.ws / ".tasks").exists())

    def gpg(self) -> tuple[Path, Path]:
        """Returns (its path, the log)."""
        log = self.ws / ".scratch" / "gpg.log"
        return self.script(
            "gpg",
            f'echo "$@" >>"{log}"\ncat >/dev/null\n'
            "printf '\\n[GNUPG:] SIG_CREATED D 1 8 00 0 0\\n' >&2\n"
            "printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nstub\\n'\n"
            "printf -- '-----END PGP SIGNATURE-----\\n'\n",
        ), log

    def signing(self, gpg: Path) -> None:
        count = int(self.git_env["GIT_CONFIG_COUNT"])
        self.git_env.update(
            {
                "GIT_CONFIG_COUNT": str(count + 2),
                f"GIT_CONFIG_KEY_{count}": "commit.gpgSign",
                f"GIT_CONFIG_VALUE_{count}": "true",
                f"GIT_CONFIG_KEY_{count + 1}": "gpg.program",
                f"GIT_CONFIG_VALUE_{count + 1}": str(gpg),
            }
        )

    def stopped_merge(self, *merge: str) -> Path:
        """Returns the task worktree."""
        self.epc("worktree", "merge", "feat/x", ok=False)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        if merge:
            host_git("merge", "--abort", cwd=checkout)
            subprocess.run(["git", *merge], cwd=checkout, capture_output=True, env=HOST_ENV)
        (checkout / "feature.txt").write_text("both\n")
        host_git("add", "-A", cwd=checkout)
        host_git("commit", "-q", "--no-edit", cwd=checkout)
        return checkout

    def tagged_merge(self, gpg: Path) -> tuple[Path, str]:
        """Returns (the task worktree, main's head)."""
        signed = ["-c", f"gpg.program={gpg}", "-c", "user.signingKey=k"]
        _, main = self.moved_main(name="feature.txt")
        host_git("fetch", "-q", str(self.remote), "main", cwd=self.primary)
        host_git(*signed, "tag", "-s", "v1", "-m", "v1", main, cwd=self.primary)
        checkout = self.stopped_merge(*signed, "merge", "-q", "--no-ff", "v1")
        self.assertIn(
            f"\nmergetag object {main}\n", host_git("cat-file", "commit", "HEAD", cwd=checkout)
        )
        return checkout, main

    def test_epc_worktree_merge_refuses_a_merge_holding_a_mergetag_in_one_line(self) -> None:
        self.app()
        checkout, main = self.tagged_merge(self.gpg()[0])
        head = host_git("rev-parse", "HEAD", cwd=checkout)
        run = self.epc("worktree", "merge", "--continue", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        for part in (
            "`epc worktree merge --abort feat/x`",
            "`epc worktree merge feat/x main`",
        ):
            self.assertIn(part, run.stderr)
        self.assertEqual(host_git("rev-parse", "HEAD", cwd=checkout), head)
        self.assertIsNone(self.pushed())

    def test_epc_worktree_merge_continue_keeps_the_encoding_header_of_the_merge_it_signs(
        self,
    ) -> None:
        self.app()
        gpg, log = self.gpg()
        self.moved_main(name="feature.txt")
        checkout = self.stopped_merge()
        host_git(
            "-c",
            "i18n.commitEncoding=ISO-8859-1",
            "commit",
            "-q",
            "--amend",
            "--no-edit",
            cwd=checkout,
        )
        self.assertIn(
            "\nencoding ISO-8859-1\n", host_git("cat-file", "commit", "HEAD", cwd=checkout)
        )
        self.signing(gpg)
        self.epc("worktree", "merge", "--continue", "feat/x")
        made = host_git("cat-file", "commit", "feat/x", cwd=self.primary)
        self.assertIn("\nencoding ISO-8859-1\n", made)
        self.assertIn("\ngpgsig -----BEGIN PGP SIGNATURE-----", made)
        self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        self.assertTrue(log.exists())

    def test_epc_task_finish_with_an_app_refuses_where_the_feature_issues_owner_line_names_another_bot_pushing_nothing_and_keeping_the_task_worktree(
        self,
    ) -> None:
        self.app()
        checkout = self.task()
        self.feature_issue(
            body="- Owner: `other[bot]`\n\n## Tasks\n\n- [ ] `#18.1` First: In progress "
            "(`task/feat/x/repo-18.1`)"
        )
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                "epc task finish: feat/x is owned by other[bot], its feature issue's Owner line says; leave the branch, or at the "
                "user's word run `epc worktree add feat/x --take`"
            ],
        )
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(
            host_git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1"
        )
        self.assertEqual(host_git("status", "--porcelain", cwd=checkout), "")

    def test_epc_task_finish_rerun_with_the_app_refuses_where_another_bot_owns_the_feature_pushing_nothing(
        self,
    ) -> None:
        self.task()
        self.finish(ok=False, env={"EPICYCLE_AGENT": "1"})
        head = host_git("rev-parse", "feat/x", cwd=self.primary)
        self.app()
        self.feature_issue(
            body="- Owner: `other[bot]`\n\n## Tasks\n\n- [ ] `#18.1` First: In progress "
            "(`task/feat/x/repo-18.1`)"
        )
        run = self.epc("task", "finish", "repo#18.1", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                "epc task finish: feat/x is owned by other[bot], its feature issue's Owner line says; leave the branch, or at the "
                "user's word run `epc worktree add feat/x --take`"
            ],
        )
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertEqual(host_git("rev-parse", "feat/x", cwd=self.primary), head)

    def test_epc_task_finish_of_a_feature_another_bot_takes_mid_write_finishes_warning_with_the_refusal(
        self,
    ) -> None:
        self.app()
        self.task()
        taken = self.body().replace(NAME, "other[bot]")
        self.assertNotEqual(taken, self.body())
        self.host.between(
            f"/repos/{REPO}/issues/18",
            lambda: self.host.edit(REPO, 18, editor="other[bot]", body=taken),
        )
        run = self.finish()
        self.assertIn(
            "epc: feat/x is owned by other[bot], its feature issue's Owner line says; leave the branch, or at "
            "the user's word run `epc worktree add feat/x --take`\n",
            run.stdout,
        )
        self.assertNotIn("went unwritten", run.stdout)
        self.assertEqual(self.body(), taken)
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_task_finish_with_an_app_warns_where_the_owner_line_goes_unread_and_finishes(
        self,
    ) -> None:
        self.app()
        self.task()
        self.host.deny(f"/repos/{REPO}/issues", 503, "unavailable")
        run = self.finish()
        self.assertIn("epc: the Owner line of feat/x went unread: ", run.stdout)
        self.assertIn("; going on as its owner\n", run.stdout)
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_task_finish_with_an_app_finishes_where_the_owner_line_names_the_workspace_in_another_case(
        self,
    ) -> None:
        self.app()
        self.feature_issue(
            body=f"- Owner: `Agents[bot]/{ID.upper()}`\n\n## Tasks\n\n- [ ] `#18.1` First: Planned"
        )
        self.task()
        self.finish()
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_task_finish_without_an_app_commits_as_the_user_and_pushes_as_configured(
        self,
    ) -> None:
        self.task()
        self.finish()
        self.assertEqual(self.idents("feat/x"), [self.USER, self.USER])
        self.assertEqual(self.pushed(), host_git("rev-parse", "feat/x", cwd=self.primary))
        self.assertEqual(self.host.git_requests, [])

    def test_epc_task_finish_in_an_agent_session_with_an_account_leaves_the_rerun_to_the_user_outside_it(
        self,
    ) -> None:
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["agent"] = {"account": "octo-agent"}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.task()
        run = self.finish(ok=False, env={"EPICYCLE_AGENT": "1"})
        [line] = run.stderr.splitlines()
        for value in (
            "octo-agent",
            "`epc task finish repo#18.1 feat/x",
            "outside the agent's session",
        ):
            self.assertIn(value, line)
        for value in ("then run", "epc agent setup"):
            self.assertNotIn(value, line)
        self.assertIsNone(self.pushed())

    def test_epc_task_finish_in_an_agent_session_without_the_app_commits_locally_and_names_agent_setup(
        self,
    ) -> None:
        self.task()
        self.host.writes.clear()
        run = self.finish(ok=False, env={"EPICYCLE_AGENT": "1"})
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("epc agent setup", run.stderr)
        self.assertEqual(
            host_git("log", "-1", "--format=%B", "feat/x", cwd=self.primary).strip(),
            "feat: add the first\n\nTask: #18.1",
        )
        self.assertFalse((self.ws / ".tasks" / "feat/x" / "repo-18.1").exists())
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.git_requests, [])


class NameRulesTest(unittest.TestCase):
    def test_task_folders_sort_by_their_numbers_with_other_folders_last(self) -> None:
        self.assertEqual(
            sorted(["stray", "my-lib-10.1", "my-lib-9.1"], key=listing.task_order),
            ["my-lib-9.1", "my-lib-10.1", "stray"],
        )

    def test_a_folder_named_by_a_superscript_digit_sorts_as_outside_the_task_form(self) -> None:
        self.assertEqual(
            sorted(["\u00b2", "app-1.2"], key=listing.task_order), ["app-1.2", "\u00b2"]
        )

    def test_a_typed_branch_with_one_or_more_slashes_is_a_feature_name(self) -> None:
        for branch in ("feat/x", "fix/a/b"):
            with self.subTest(branch=branch):
                worktree.check_feature_name(branch)

    def test_the_take_command_of_a_several_repo_workspace_names_the_repo(self) -> None:
        ws = layout.Workspace("ws", {"app": {}, "lib": {}})
        self.assertEqual(
            worktree.take_command(ws, "app", "feat/x", based=True),
            "epc worktree add feat/x --repo app --base <branch> --take",
        )

    def test_an_issues_url_names_its_repo_and_number(self) -> None:
        host, repo, number = provider.parse_name("https://github.com/example/lib/issues/12")
        self.assertIsNotNone(host)
        self.assertEqual((repo, number), ("example/lib", 12))


class TaskNameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(dir=TMP))
        origins = {"lib": "git@github.com:owner/tool.git", "app": "/srv/app.git"}
        repos = {name: {"remotes": {"origin": origin}} for name, origin in origins.items()}
        for name in repos:
            (self.ws / "main" / name / ".git").mkdir(parents=True)
        self.workspace = layout.Workspace(self.ws, repos)

    def test_each_name_of_a_task_reads_as_one_task(self) -> None:
        for typed in ("lib#12.3", "Owner/Tool#12.3", "#12.3", "12.3"):
            with self.subTest(typed=typed):
                task = worktree.task_named(self.workspace, typed, self.ws / "main" / "lib")
                self.assertEqual(task, "lib#12.3")
                self.assertEqual((task.repo, task.number, task.name), ("lib", 12, "#12.3"))

    def test_a_bare_name_takes_the_repo_of_the_checkout_holding_the_current_directory(
        self,
    ) -> None:
        task = worktree.task_named(self.workspace, "0.1", self.ws / "main" / "app")
        self.assertEqual((task, task.patch), ("app#0.1", True))

    def test_a_name_without_one_repo_of_the_workspace_is_refused_naming_the_repos(self) -> None:
        for typed, said in (
            ("12.3", "lib, app"),
            ("web#12.3", "lib, app"),
            ("owner/web#12.3", "owner/web"),
        ):
            with self.subTest(typed=typed), self.assertRaisesRegex(Failure, said):
                worktree.task_named(self.workspace, typed, self.ws)


class PushRuleTest(unittest.TestCase):
    URL = "http://h.invalid/o/r.git"

    def test_epcs_push_takes_the_rule_git_takes_among_rules_of_equal_length(self) -> None:
        mapped = worktree.config_env(
            [(f"url.{self.URL}.insteadOf", self.URL), (f"url.{self.URL}.pushInsteadOf", self.URL)],
            0,
        )
        rules = {
            "bases": '[url "A/"]\n\tpushInsteadOf = http://h.invalid/\n[url "B/"]\n\tpushInsteadOf = '
            'http://h.invalid/o\n[url "A/"]\n\tpushInsteadOf = http://h.invalid/o\n',
            "full URL": f'[url "C/"]\n\tpushInsteadOf = {self.URL}\n',
            "prefix": '[url "git@h.invalid:"]\n\tpushInsteadOf = http://h.invalid/\n',
            "full URL insteadOf": f'[url "C/"]\n\tinsteadOf = {self.URL}\n',
        }
        for name, text in rules.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                host_git("init", "-q", cwd=folder)
                host_git("remote", "add", "probe", self.URL, cwd=folder)
                with open(Path(folder) / ".git" / "config", "a") as out:
                    out.write(text)
                for env in ({}, mapped):
                    wanted = subprocess.run(
                        ["git", "remote", "get-url", "--push", "probe"],
                        cwd=folder,
                        capture_output=True,
                        text=True,
                        env=dict(HOST_ENV, **env),
                    ).stdout.strip()
                    with mock.patch.dict(os.environ, HOST_ENV, clear=True):
                        self.assertEqual(worktree.pushed_to(folder, self.URL, env)[0], wanted)


if __name__ == "__main__":
    unittest.main()
