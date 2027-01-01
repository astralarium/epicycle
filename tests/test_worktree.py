"""epc feature start and take, epc worktree remove and list, and epc task start."""

from __future__ import annotations

import base64
import builtins
import contextlib
import errno
import io
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from collections.abc import Generator
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

from cases import HostCase
from cases import WorktreeTestCase
from cases import worktree_template as template
from hoststub import HOOKLESS
from hoststub import ID
from hoststub import NAME
from hoststub import HostStub
from hoststub import orchestrator
from kit import ENV
from kit import EPC
from kit import LIB
from kit import REPO
from kit import SETUP
from kit import agent_cache
from kit import contents
from kit import epc_branch
from kit import git
from kit import git_reporting
from kit import run
from kit import snapshot
from kit import tmp
from kit import unannounced

from epicycle import agent
from epicycle import environment
from epicycle import feature
from epicycle import hooks
from epicycle import layout
from epicycle import listing
from epicycle import lock
from epicycle import provider
from epicycle import tracking
from epicycle import workspace
from epicycle import worktree
from epicycle.git import Failure
from epicycle.git import run_git

FIX = "; run `epc task finish app#1.1 -m <message>`, or `epc task cancel app#1.1 --reason <text>`"


class WorktreeTemplateTest(WorktreeTestCase):
    def test_no_file_or_link_of_a_copied_workspace_names_the_templates_path(self) -> None:
        names = ("app", "lib")
        self.workspace(*names)
        path = os.fsencode(template(names)[0])
        for item, content in contents(self.dir):
            self.assertNotIn(path, content, item)


class StoppedRunTest(WorktreeTestCase):
    """A run killed ahead of a git command that writes, or of a setup command."""

    ADD = ("feature", "start", "feat/x", "--repo", "app")
    START = ("task", "start", "app#1.1", "feat/x")
    MERGE = ("feature", "merge", "feat/x", "--repo", "app")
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
        task = {self.START: "app-1.1", self.MERGE: "merge"}.get(command)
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
        made = re.compile(" already has (?!the base )")
        if result.returncode and not made.search(result.stderr):
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            named = re.findall("`([^`]+)`", result.stderr)[-1]
            argv = shlex.split(named)
            if argv[0] == "epc":
                self.epc(*argv[1:], cwd=ws)
            else:
                run(*argv, cwd=ws, env=self.env)
            result = self.epc(*command, cwd=ws, check=False)
            if not made.search(result.stderr):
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

    def test_epc_feature_start_run_again_after_a_stop_at_any_step_finishes(self) -> None:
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

    def test_epc_feature_merge_run_again_after_a_stop_finishes_or_names_the_abort(self) -> None:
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
        # Without a check.task, no check turn holds the second run back.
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

    def test_a_removal_and_a_start_refuse_a_worktree_whose_setup_still_runs(self) -> None:
        for command, repo in (
            (("worktree", "remove", "feat/x"), "app"),
            (self.ADD, "app"),
            (("feature", "start", "feat/x", "--repo", "lib"), "lib"),
        ):
            with self.subTest(command=command[1], repo=repo):
                ws, folder = self.prepared(self.ADD)
                said = self.dir / "said"
                second = shlex.join(
                    ["env", "-u", "KIT_TEST_STOP", f"PATH={self.env['PATH']}"]
                    + [sys.executable, "-B", str(EPC), *command]
                )
                then = f"(cd {ws} && {second}) >{said} 2>&1; echo $? >>{said}"
                added = self.stop(self.ADD, ws, then=then, at=f"setup {repo}")
                assert added is not None
                self.assertEqual(added.returncode, 0, added.stderr)
                *lines, status = said.read_text().splitlines()
                self.assertEqual(status, "1", lines)
                self.assertRegex("\n".join(lines), rf"process \d+ is adding {folder}/{repo}")
                self.assert_done(self.ADD, ws, folder)

    def kind_of(self, checkout: Path) -> str | None:
        found = layout.locate(checkout)
        assert found is not None
        return found.kind

    def reftable(self) -> None:
        """Makes each repo the test creates from here on one with reftable refs."""
        self.env = dict(self.env, GIT_DEFAULT_REF_FORMAT="reftable")

    def test_an_unfinished_peer_reads_as_a_peer_with_reftable_refs_and_a_rerun_sets_it_up(
        self,
    ) -> None:
        self.setUp()
        self.reftable()
        ws = self.workspace("app", "lib")
        folder = ws / "feat/x"
        self.assertIsNotNone(self.stop(self.ADD, ws, at="setup lib"))
        self.assertEqual(git("rev-parse", "--show-ref-format", cwd=folder / "lib"), "reftable")
        self.assertEqual(self.kind_of(folder / "lib"), "peer")
        self.rerun(self.ADD, ws)
        self.assert_done(self.ADD, ws, folder)

    def test_a_setup_that_fails_names_the_rerun_which_finishes(self) -> None:
        for repo in ("app", "lib"):
            with self.subTest(repo):
                ws, folder = self.prepared(self.ADD)
                failed = self.stop(self.ADD, ws, then="exit 1", at=f"setup {repo}")
                assert failed is not None
                self.assertEqual(failed.returncode, 1, failed.stderr)
                again = shlex.join(["epc", *self.ADD])
                self.assertIn(f"run `{again}` again", failed.stderr)
                self.assertTrue(layout.mark_of(self.admin_of(folder / "app")).unfinished)
                self.epc(*self.ADD, cwd=ws)
                self.assert_done(self.ADD, ws, folder)

    def test_a_start_killed_once_a_peer_is_on_the_branch_is_finished_by_a_rerun(self) -> None:
        take = ("feature", "start", "feat/x", "--repo", "lib")
        then = '"$real" "$@"; kill -9 $PPID; exit 1'
        for committed in (False, True):
            with self.subTest(committed=committed):
                ws, folder = self.prepared(self.ADD)
                self.epc(*self.ADD, cwd=ws)
                target = folder / "lib"
                self.assertIsNotNone(self.stop(take, ws, then=then, at="switch -q"))
                if committed:
                    self.commit(target)
                reason = self.admin_of(target) / "locked"
                head, held = self.head("HEAD", target), reason.read_text()
                self.epc("sync", cwd=ws)
                self.assertEqual(git("branch", "--show-current", cwd=target), "feat/x")
                self.assertEqual((self.head("HEAD", target), reason.read_text()), (head, held))
                self.epc(*take, cwd=ws)
                self.assertEqual(self.kind_of(target), "feature")
                self.assertFalse(reason.exists())
                self.epc("task", "start", "lib#2.1", "feat/x", cwd=ws)

    def test_epc_sync_moves_no_peer_during_its_setup(self) -> None:
        ws, folder = self.prepared(self.ADD)
        said = self.dir / "said"
        sync = shlex.join(
            ["env", "-u", "KIT_TEST_STOP", f"PATH={self.env['PATH']}"]
            + [sys.executable, "-B", str(EPC), "sync"]
        )
        # Origin's main moves once the peer is added, so a sync has somewhere to move it.
        scratch = self.dir / "moved"
        push = (
            f"git clone -q {self.dir}/lib.git {scratch} && "
            f"git -C {scratch} commit -q --allow-empty -m 'feat: more' && "
            f"git -C {scratch} push -q origin HEAD:main"
        )
        then = f"{push}; (cd {ws} && {sync}) >{said} 2>&1; git rev-parse HEAD >>{said}"
        added = self.stop(self.ADD, ws, then=then, at="setup lib")
        assert added is not None
        self.assertEqual(added.returncode, 0, added.stderr)
        head = self.head("HEAD", folder / "lib")
        lines = said.read_text().splitlines()
        self.assertEqual(lines[-1], head, lines)
        self.assertNotEqual(head, self.head("HEAD", scratch))

    def test_a_finish_after_a_killed_start_takes_the_task_for_a_task(self) -> None:
        for refs in ("files", "reftable"):
            with self.subTest(refs):
                self.setUp()
                if refs == "reftable":
                    self.reftable()
                ws = self.workspace("app", "lib")
                self.epc(*self.ADD, cwd=ws)
                checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
                self.assertIsNotNone(self.stop(self.START, ws, at="setup app"))
                self.assertEqual(self.kind_of(checkout), "task")
                self.commit(checkout)
                self.epc(*self.FINISH, cwd=ws)
                primary = ws / "main" / "app"
                self.assertEqual(git("branch", "--list", "task/*", cwd=primary), "")

    def test_a_drop_after_a_stop_leaves_no_branch_or_worktree(self) -> None:
        remove = ("worktree", "remove", "app#1.1")
        abort = ("feature", "merge", "--abort", "feat/x")
        for command, at, drop in (
            (self.START, "setup lib", remove),
            (self.MERGE, "setup lib", abort),
            (self.MERGE, "worktree remove -f -f {}/lib", abort),
            (self.MERGE, "worktree remove {}/app", abort),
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
  case "$ran" in *"bin/epc lock "*) ;; *"bin/epc "*) kill -9 $all; break;; esac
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
            git("commit", "-qam", "feat: edit", cwd=at)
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
        git("merge", "-q", late[:12], cwd=other)
        self.epc(*self.FINISH, cwd=ws)
        self.assertNotIn(branch, self.branches(ws))
        self.assertTrue((other / "late.txt").exists())

    REMOVE = ("worktree", "remove", "feat/x")
    REMOVE_TASK = ("worktree", "remove", "app#1.1")

    def removable(self, command: tuple[str, ...]) -> tuple[Path, Path]:
        """(a fresh workspace, the folder of app and its peer lib that command removes)."""
        self.setUp()
        ws = self.workspace("app", "lib")
        self.epc(*self.ADD, cwd=ws)
        folder = ws / "feat/x"
        if command == self.REMOVE_TASK:
            self.epc(*self.START, cwd=ws)
            folder = ws / ".tasks" / "feat/x" / "app-1.1"
        elif command == ("sync",):
            self.commit(folder / "app")
            git("push", "-q", "-u", "origin", "feat/x", cwd=folder / "app")
            self.publish(folder / "app", "HEAD:main")
        return ws, folder

    def assert_removed(self, ws: Path, folder: Path) -> None:
        self.assertFalse(folder.exists())
        self.assertEqual(list((ws / workspace.REMOVED).iterdir()), [])
        for repo in ("app", "lib"):
            listed = git("worktree", "list", "--porcelain", cwd=ws / "main" / repo)
            self.assertNotIn(str(folder), listed)

    def test_a_removal_killed_inside_git_leaves_no_half_folder_and_a_rerun_finishes(self) -> None:
        for command, repo in (
            (self.REMOVE, "app"),
            (self.REMOVE, "lib"),
            (self.REMOVE_TASK, "app"),
            (self.REMOVE_TASK, "lib"),
            (("sync",), "app"),
            (("sync",), "lib"),
        ):
            with self.subTest(command=command[-1], repo=repo):
                ws, folder = self.removable(command)
                force = "-f -f " if repo == "lib" else ""
                self.kill_at(f"worktree remove {force}{folder / repo}", ws, command)
                self.assertFalse((folder / repo).exists())
                # epc sync keeps a folder with no worktree on disk; the removal finishes it.
                again = self.REMOVE if (command, repo) == (("sync",), "app") else command
                self.epc(*again, cwd=ws)
                self.assert_removed(ws, folder)

    def test_a_merge_killed_as_it_removes_its_worktree_names_the_abort_that_finishes(self) -> None:
        ws, folder = self.prepared(self.MERGE)
        self.kill_at(f"worktree remove {folder / 'app'}", ws, self.MERGE)
        abort = ("feature", "merge", "--abort", "feat/x")
        for command in (("feature", "merge", "--continue", "feat/x"), ("sync",)):
            result = self.epc(*command, cwd=ws, check=False)
            self.assertIn(f"`epc {shlex.join(abort)}`", result.stdout + result.stderr)
        self.epc(*abort, cwd=ws)
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertNotIn(str(folder), git("worktree", "list", cwd=ws / "main" / "app"))
        said = self.refused("--continue", "feat/x", cwd=ws, command="feature", action="merge")
        self.assertNotIn("--abort", said)

    def test_a_record_that_git_cannot_drop_is_named_and_a_rerun_finishes(self) -> None:
        ws, folder = self.removable(self.REMOVE)
        at = f"worktree remove {folder / 'app'}"
        result = self.stop(self.REMOVE, ws, then="echo fatal: no space >&2; exit 128", at=at)
        assert result is not None
        self.assertEqual(result.returncode, 1, result.stdout)
        for text in (f"{folder / 'app'} is gone", "no space", "`epc worktree remove feat/x`"):
            self.assertIn(text, result.stderr)
        self.epc(*self.REMOVE, cwd=ws)
        self.assert_removed(ws, folder)

    def test_a_second_removal_at_the_same_moment_leaves_nothing_behind(self) -> None:
        for command in (self.REMOVE, self.REMOVE_TASK, ("sync",)):
            with self.subTest(command=command[-1]):
                ws, folder = self.removable(command)
                second = shlex.join(
                    ["env", f"PATH={self.env['PATH']}", sys.executable, "-B", str(EPC), *command]
                )
                then = f'(cd {ws} && {second}) >&2; exec "$real" "$@"'
                first = self.stop(command, ws, then=then, at=f"worktree remove {folder / 'app'}")
                assert first is not None
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assert_removed(ws, folder)

    def test_a_sync_keeps_the_folder_of_a_peer_that_stays_and_names_a_stuck_folder_once(
        self,
    ) -> None:
        ws, _ = self.removable(("sync",))
        for number in (1, 2):
            self.epc("task", "start", f"app#1.{number}", "feat/x", cwd=ws)
        kept, gone = (ws / ".tasks" / "feat/x" / f"app-1.{number}" for number in (1, 2))
        stuck = ws / workspace.REMOVED / "stuck"
        (stuck / "ro").mkdir(parents=True)
        (stuck / "ro" / "file").write_text("x\n")
        (stuck / "ro").chmod(0o555)
        self.env["KIT_TEST_TEARDOWN"] = 'case "$PWD" in */app-1.1/lib) exit 3;; esac'
        try:
            result = self.epc("sync", cwd=ws, check=False)
        finally:
            (stuck / "ro").chmod(0o755)
        self.assertEqual({path.name for path in kept.iterdir()}, {"app", "lib"})
        self.assertFalse(gone.exists(), result.stderr)
        if os.geteuid():
            self.assertEqual(result.stdout.count(f"cannot delete {stuck}"), 1, result.stdout)

    def test_a_peer_with_a_commit_on_no_branch_whose_folder_is_gone_stays(self) -> None:
        for command, again in (
            (self.REMOVE, self.REMOVE),
            (self.REMOVE, ("sync",)),
            (self.REMOVE_TASK, self.START),
        ):
            with self.subTest(again=again):
                ws, folder = self.removable(command)
                self.commit(folder / "lib")
                head = self.head("HEAD", folder / "lib")
                shutil.rmtree(folder / "lib")
                result = self.epc(*again, cwd=ws, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"branch <name> {head[:12]}", result.stderr)
                listed = git("worktree", "list", "--porcelain", cwd=ws / "main" / "lib")
                self.assertIn(head, listed)
                said = self.epc("doctor", cwd=ws, check=False).stderr
                step = rf"branch <name> {head[:7]}.*worktree remove"
                self.assertRegex(said, step)
                broken = ws / "main" / "lib" / ".git" / "refs" / "remotes" / "origin" / "gone"
                broken.write_text(f"{'1' * 40}\n")
                self.assertRegex(self.epc("doctor", cwd=ws, check=False).stderr, step)

    def test_a_sync_in_a_teardown_puts_no_peer_back(self) -> None:
        for command in (self.REMOVE, self.REMOVE_TASK):
            with self.subTest(command=command):
                ws, folder = self.removable(command)
                sync = f"cd {shlex.quote(str(ws))}; {sys.executable} {EPC} sync"
                self.env["KIT_TEST_TEARDOWN"] = f'case "$PWD" in */app) {sync};; esac'
                self.epc(*command, cwd=ws)
                self.assert_removed(ws, folder)

    def test_a_teardown_that_fails_keeps_the_whole_folder(self) -> None:
        for name in ("app", "lib"):
            with self.subTest(name):
                ws, folder = self.removable(self.REMOVE)
                self.env["KIT_TEST_TEARDOWN"] = f'case "$PWD" in */{name}) exit 3;; esac'
                said = self.refused("feat/x", cwd=ws, action="remove")
                self.assertIn(f"exited 3 in {folder / name}", said)
                self.assertTrue(all((folder / one / ".git").is_file() for one in ("app", "lib")))

    def test_a_worktree_on_another_disk_stays_and_the_user_deletes_its_folder(self) -> None:
        ws, folder = self.removable(self.REMOVE)
        rename, stderr = Path.rename, io.StringIO()

        def other_disk(path: Path, to: str) -> Path:
            if path.name == "lib":
                raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
            return rename(path, to)

        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(Path, "rename", other_disk),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(Failure) as raised,
        ):
            worktree.remove(["feat/x"], ws)
        said = str(raised.exception)
        self.assertIn(f"{folder / 'lib'} stays", said)
        self.assertIn("ask the user to delete the folder, then run `epc worktree remove", said)
        self.assertTrue((folder / "app" / ".git").is_file())
        shutil.rmtree(folder / "lib")
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(Path, "rename", other_disk),
        ):
            worktree.remove(["feat/x"], ws)
        self.assert_removed(ws, folder)

    @unittest.skipIf(os.geteuid() == 0, "root writes to a folder without write permission")
    def test_a_folder_that_cannot_be_moved_or_deleted_is_named(self) -> None:
        ws, _, checkout = self.task()
        finish = ("app#1.1", "feat/x", "-m", "feat: work")
        (checkout / "build.log").mkdir()
        (checkout / "build.log" / "out.txt").write_text("out\n")
        (checkout / "build.log").chmod(0o555)
        before = dict(contents(checkout))
        checkout.parent.chmod(0o555)
        try:
            said = self.refused(*finish, cwd=ws, command="task", action="finish")
        finally:
            checkout.parent.chmod(0o755)
        self.assertIn(f"{checkout} stays", said)
        self.assertEqual(dict(contents(checkout)), before)
        self.assertNotIn("delete", said)
        said = self.epc("task", "finish", *finish, cwd=ws).stdout
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        (left,) = (ws / workspace.REMOVED).iterdir()
        self.assertIn(f"cannot delete {left}", said)
        (left / "build.log").chmod(0o755)
        self.epc("sync", cwd=ws)
        self.assertFalse(left.exists())

    def test_a_folder_that_git_does_not_record_as_the_worktree_stays_at_a_removal(self) -> None:
        for other in ("a clone", "a worktree of a clone", "a link to the primary checkout"):
            with self.subTest(other):
                ws, folder = self.removable(self.REMOVE)
                primary, target = ws / "main" / "app", folder / "app"
                target.rename(self.dir / "away")
                if other == "a clone":
                    git("clone", "-q", "--branch", "feat/x", primary, target, cwd=ws)
                    kept = target
                elif other == "a worktree of a clone":
                    git("clone", "-q", primary, self.dir / "other" / "app", cwd=self.dir)
                    clone = self.dir / "other" / "app"
                    git("worktree", "add", "-q", "--detach", target, cwd=clone)
                    kept = target
                else:
                    git("switch", "-q", "--ignore-other-worktrees", "feat/x", cwd=primary)
                    target.symlink_to(primary)
                    kept = primary
                said = self.refused("feat/x", cwd=ws, action="remove")
                self.assertIn(str(target), said)
                self.assertTrue((kept / ".git").exists() and (kept / "README.md").is_file())

    def test_a_detached_worktree_of_the_users_stays_at_a_cancel_and_a_sync(self) -> None:
        self.setUp()
        ws = self.workspace("app", "lib")
        self.epc(*self.ADD, "--peers", "none", cwd=ws)
        feature = ws / "feat/x" / "app"
        self.commit(feature)
        git("push", "-q", "-u", "origin", "feat/x", cwd=feature)
        self.publish(feature, "HEAD:main")
        mine = ws / "feat/x" / "lib"
        git("worktree", "add", "-q", "--detach", mine, "main", cwd=ws / "main" / "lib")
        with mock.patch.dict(os.environ, self.env, clear=True):
            folders, _ = worktree.discarding(worktree.load(ws), "app", "feat/x", "epc x")
        judged = [one.target.name for _, removals in folders for one in removals]
        self.assertEqual(judged, ["app"])
        self.epc("sync", cwd=ws)
        self.assertTrue((mine / ".git").is_file())


class UnfinishedTest(unittest.TestCase):
    def test_unfinished_takes_a_stopped_runs_worktree_and_refuses_a_live_or_half_made_one(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=tmp()))
        target, admin = folder / "app", folder / "admin"
        target.mkdir()
        admin.mkdir()
        (target / ".git").write_text(f"gitdir: {admin}\n")
        ended = subprocess.Popen(["true"])
        ended.wait()
        parent = os.getppid()
        live = layout.unfinished_reason(False, parent, lock.started(parent))
        dead = layout.unfinished_reason(False, ended.pid, "1")
        # The live number, taken by another program since.
        reused = layout.unfinished_reason(False, parent, "1")
        unread = layout.unfinished_reason(False, parent, lock.UNREAD)
        for reason, index, said in (
            (dead, True, None),
            (reused, True, None),
            (unread, True, f"process {os.getppid()} "),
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


class UnlockStepTest(unittest.TestCase):
    def test_a_locked_worktrees_refusal_holds_its_path_its_reason_and_the_unlock_command(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=tmp()))
        target, admin = folder / "app", folder / "admin"
        admin.mkdir()
        unlock = f"`git -C {folder} worktree unlock {target}`"
        for reason, said in (
            (
                "on a usb disk\n\x1b[31m",
                f'{target} is locked (reason: "on a usb disk\\n\\x1b[31m")',
            ),
            ("", f"{target} is locked;"),
        ):
            with self.subTest(reason=reason):
                (admin / "locked").write_text(reason)
                refusal = worktree.unlock_step(folder, target, admin)
                self.assertIn(said, refusal)
                self.assertIn(unlock, refusal)


class FeatureStartTest(WorktreeTestCase):
    def test_epc_feature_start_with_a_git_below_the_floor_on_path_refuses_and_changes_nothing(
        self,
    ) -> None:
        ws = self.workspace("app")
        before = snapshot(ws)
        self.env = git_reporting(self.dir / "old-git", self.env)
        self.assertEqual(
            self.refused("feat/x", cwd=ws),
            "epc feature start: needs git 2.54 or later; found git 2.53.0\n",
        )
        self.assertEqual(snapshot(ws), before)

    def test_epc_feature_start_puts_a_feature_worktree_under_the_branch_folder_on_a_branch_created_from_origins_default_branch(
        self,
    ) -> None:
        ws = self.workspace("app")
        tip = self.push_commit("app")
        out = self.epc("feature", "start", "feat/x", cwd=ws).stdout
        feature = ws / "feat/x" / "app"
        self.assertIn(f"epc: added {feature} on the new branch feat/x from main", out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(self.branch_config("branch.feat/x.remote", feature), "")

    def test_epc_feature_start_shares_a_root_folder_with_the_users_files(self) -> None:
        ws = self.workspace("app")
        (ws / "Docs").mkdir()
        (ws / "Docs" / "notes.txt").write_text("mine\n")
        self.epc("feature", "start", "docs/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "docs" / "x" / "app"), "docs/x")
        self.assertEqual((ws / "Docs" / "notes.txt").read_text(), "mine\n")

    def test_epc_feature_start_starts_a_new_feature_branch_at_upstreams_default_branch_in_a_repo_listing_upstream(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        run("git", "clone", "-q", "--bare", self.dir / "app.git", self.dir / "up.git", cwd=self.dir)
        tip = self.push_commit("up")
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = "https://github.com/up/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        git("remote", "add", "upstream", str(self.dir / "up.git"), cwd=primary)
        out = self.epc("feature", "start", "feat/x", cwd=ws).stdout
        feature = ws / "feat/x" / "app"
        self.assertIn(f"epc: added {feature} on the new branch feat/x from upstream/main", out)
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertNotEqual(self.head("origin/main", primary), tip)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", feature), "main")
        self.assertEqual(self.branch_config("branch.feat/x.epicycleStart", feature), tip)

    def test_epc_feature_start_follows_upstreams_renamed_default_branch(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        upstream = self.dir / "up.git"
        run("git", "clone", "-q", "--bare", self.dir / "app.git", upstream, cwd=self.dir)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = "https://github.com/up/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        git("remote", "add", "upstream", str(upstream), cwd=primary)
        git("fetch", "-q", "upstream", cwd=primary)
        git("remote", "set-head", "upstream", "main", cwd=primary)
        git("branch", "-m", "main", "trunk", cwd=upstream)
        git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=upstream)
        out = self.epc("feature", "start", "feat/x", cwd=ws).stdout
        self.assertIn(
            f"epc: added {ws / 'feat/x' / 'app'} on the new branch feat/x from upstream/trunk", out
        )

    def test_epc_feature_take_takes_a_branch_patch_1_that_origin_holds(self) -> None:
        ws = self.workspace("app")
        tip = self.push_commit("app", "patch-1")
        out = self.epc("feature", "take", "patch-1", cwd=ws).stdout
        feature = ws / "patch-1" / "app"
        self.assertIn(f"epc: added {feature} on patch-1 from origin/patch-1", out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "patch-1")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(self.branch_config("branch.patch-1.remote", feature), "origin")
        self.assertEqual(self.branch_config("branch.patch-1.merge", feature), "refs/heads/patch-1")

    def test_epc_feature_start_of_a_branch_on_origin_names_taking_it_over_at_the_users_word(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.push_commit("app", "feat/x")
        for args in ((), ("--base", "main")):
            with self.subTest(args=args):
                stderr = self.refused("feat/x", *args, cwd=ws)
                self.assertEqual(
                    stderr,
                    "epc feature start: feat/x exists on origin; name another branch, or if the "
                    "user asks, run `epc feature take feat/x`\n",
                )
                self.assertFalse((ws / "feat/x").exists())
                self.assertEqual(git("branch", "--list", "feat/x", cwd=ws / "main" / "app"), "")

    def test_epc_feature_start_refuses_a_new_branch_fix_x_a_new_branch_epic_x_and_a_new_branch_feat_adding_no_worktree(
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
                    "epc feature start: 'feat/' is not a valid branch name\n"
                    if branch == "feat/"
                    else f"epc feature start: {branch} is not a feature name; name it "
                    f"<type>/<slug>, with <type> one of {types}\n",
                )
                self.assertEqual(sorted(ws.iterdir()), before)
                self.assertEqual(self.branches(ws), ["main"])
                self.assertEqual(
                    len(git("worktree", "list", cwd=ws / "main" / "app").splitlines()), 1
                )

    def test_epc_feature_start_resumes_a_feature_it_started_on_its_branch(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        tip = self.head("HEAD", feature)
        git("worktree", "remove", feature, cwd=ws / "main" / "app")
        self.push_commit("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)

    def test_epc_feature_start_refuses_a_local_branch_it_did_not_start_with_the_commits_only_it_holds(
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
        self.assertEqual(rerun, "epc feature start feat/x")
        run(*shlex.split(delete), cwd=ws)
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "feat/x")

    def test_epc_feature_start_names_taking_over_a_local_branch_whose_commits_origin_holds(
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
        self.assertEqual(command, "epc feature take feat/x")
        self.epc(*shlex.split(command)[1:], cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)

    def test_epc_feature_start_names_no_take_or_removal_of_a_default_branch_named_develop(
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
                    "epc feature start: develop is the default branch of app; name another branch\n",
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

    def test_epc_feature_start_of_a_branch_on_github_names_the_ways_on_of_its_pr(self) -> None:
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
                self.assertEqual(f"`epc feature take feat/{name}" in stderr, takes, stderr)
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

    def test_epc_feature_start_reads_the_prs_upstream_has_of_a_branch(self) -> None:
        host = self.github()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = "https://github.com/up/app.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host.repo("up/app")
        tip = self.push_commit("app", "feat/x")
        sent = "send/feat/x"
        host.pull("up/app", 9, "alice", head=sent, head_repo="example/app", sha=tip)
        stderr = self.refused("feat/x", cwd=self.ws)
        self.assertIn("up/app#9", stderr)
        self.assertNotIn("https://", stderr)

    def test_epc_feature_start_reads_the_feature_issue_once_for_its_refusal(self) -> None:
        host = self.github()
        self.push_commit("app", "feat/x")
        self.refused("feat/x", cwd=self.ws)
        listed = [path for path in host.server.requests if "/issues?state=open" in path]
        self.assertEqual(len(listed), 1, host.server.requests)

    def test_epc_feature_start_of_a_branch_on_origin_whose_prs_go_unread_refuses_naming_its_rerun(
        self,
    ) -> None:
        host = self.github()
        self.push_commit("app", "feat/x")
        host.deny("/repos/example/app/pulls", 500)
        stderr = self.refused("feat/x", cwd=self.ws)
        self.assertIn("run `epc feature start feat/x` again", stderr)
        # A branch with its issue needs no PR.
        host.issue("example/app", 2, "alice", title="`feat/x`: a feature")
        self.assertIn("`epc feature take feat/x`", self.refused("feat/x", cwd=self.ws))
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_task_start_refuses_an_id_outside_the_form_and_an_id_naming_a_repo_outside_the_workspace_in_one_line(
        self,
    ) -> None:
        ws, _ = self.feature()
        for task in ("1", "app-1.1", "app#1", "owner/#1.1"):
            with self.subTest(task=task):
                self.assertEqual(
                    self.refused(task, "feat/x", cwd=ws, command="task", action="start"),
                    f"epc task start: {task} is not a task; write <repo>#<n>.<k>\n",
                )
        self.assertEqual(
            self.refused("web#1.1", "feat/x", cwd=ws, command="task", action="start"),
            "epc task start: the workspace has no repo web; it has app\n",
        )
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_task_start_on_a_local_branch_epc_did_not_start_names_commands_that_work(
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
        self.epc("feature", "start", "feat/x", cwd=ws)
        feature = ws / "feat/x" / "app"
        (feature / "work.txt").write_text("work\n")
        git("add", "-A", cwd=feature)
        git("commit", "-qm", "feat: work", cwd=feature)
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
        self.assertFalse((ws / ".tasks").exists())
        self.follow(refused.stderr)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertTrue((ws / ".tasks" / "feat/x" / "app-1.1" / "app").is_dir())

    def test_the_steps_for_a_feature_worktree_in_the_folder_of_its_branch_move_it_to_its_place(
        self,
    ) -> None:
        ws, feature = self.feature()
        primary, beside = ws / "main" / "app", self.outside / "beside"
        git("worktree", "move", feature, beside, cwd=primary)
        feature.parent.rmdir()
        git("worktree", "move", beside, feature.parent, cwd=primary)
        feature.mkdir()
        (feature / "work.txt").write_text("work\n")
        refused = self.epc("task", "start", "app#1.1", "feat/x", cwd=ws, check=False).stderr
        self.assertIn(f"not {feature}; run `", refused, "the place is free once the worktree moves")
        self.follow(refused)
        self.assertEqual((feature / "app" / "work.txt").read_text(), "work\n")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)

    def test_epc_feature_start_names_the_move_of_a_worktree_in_the_folder_of_its_branch(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        for branch, repo in (("feat/x", "app"), ("feat/y", "lib")):
            with self.subTest(repo=repo):
                folder = ws / branch
                git("worktree", "add", "-q", "-b", branch, folder, cwd=ws / "main" / "app")
                (folder / "work.txt").write_text("work\n")
                self.follow(self.refused(branch, "--repo", repo, cwd=ws))
                self.assertEqual((folder / "app" / "work.txt").read_text(), "work\n")
                self.epc("feature", "start", branch, "--repo", repo, cwd=ws)
                self.assertEqual(git("branch", "--show-current", cwd=folder / repo), branch)

    def test_no_command_prints_the_move_of_a_worktree_into_or_around_another(self) -> None:
        ws = self.workspace("app", "lib")
        for case, branch, held, other in (
            ("a detached one in the folder of the branch", "feat/x", "odd", "feat/x"),
            ("one inside", "feat/y", "outer", "outer/inner"),
            ("one inside, in the folder of the branch", "feat/z", "feat/z", "feat/z/inner"),
        ):
            git("worktree", "add", "-q", "-b", branch, ws / held, cwd=ws / "main" / "app")
            git("worktree", "add", "-q", "--detach", ws / other, cwd=ws / "main" / "lib")
            for command in (
                ("feature", "start", branch, "--repo", "app"),
                ("task", "start", "app#1.1", branch),
            ):
                with self.subTest(case=case, command=command[0]):
                    refused = self.epc(*command, cwd=ws, check=False)
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    self.assertIn(str(ws / other), refused.stderr)
                    self.assertNotIn("worktree move", refused.stderr)

    def test_epc_feature_start_and_remove_name_the_move_of_a_feature_worktree(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        feature, elsewhere = ws / "feat/x" / "app", ws / "odd" / "app"
        elsewhere.parent.mkdir()
        git("worktree", "move", feature, elsewhere, cwd=ws / "main" / "app")
        self.epc("feature", "start", "feat/x", "--repo", "lib", cwd=ws)
        self.assertFalse(feature.exists())
        for action, args in (("start", ("--repo", "app")), ("remove", ())):
            with self.subTest(action=action):
                stderr = self.refused("feat/x", *args, cwd=ws, action=action)
                self.assertIn(f"worktree move {elsewhere} {feature}`", stderr)
        self.assertTrue((ws / "feat/x" / "lib").is_dir())
        out = self.epc("convert", "--dry-run", cwd=ws).stdout
        (line,) = [t for t in out.splitlines() if "to bring in " in t]
        self.follow(line)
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

    def test_epc_feature_start_writes_the_features_base_and_start_commit_to_its_branch_config(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        tip = self.push_commit("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleStart", primary), tip)
        self.commit(ws / "feat/x" / "app")
        self.epc("feature", "start", "feat/y", "--base", "feat/x", cwd=ws)
        self.epc("feature", "start", "feat/z", "--base", "origin/main", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "main")
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", primary), "feat/x")
        self.assertEqual(
            self.branch_config("branch.feat/y.epicycleStart", primary), self.head("feat/x", primary)
        )
        self.assertEqual(self.branch_config("branch.feat/z.epicycleBase", primary), "main")
        self.assertFalse((primary / ".git" / "config.worktree").exists())
        self.assertEqual(self.branch_config("extensions.worktreeConfig", primary), "")

    def test_epc_feature_start_runs_setup_in_the_new_worktree_from_the_repos_own_config_or_the_workspaces_entry(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["plain"].update(check="true", checkout={"setup": SETUP})
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.log.unlink()
        self.epc("feature", "start", "feat/x", "--repo", "app", "--repo", "plain", cwd=ws)
        self.assertEqual(
            self.log.read_text().splitlines(),
            [f"setup {ws / 'feat/x' / 'app'}", f"setup {ws / 'feat/x' / 'plain'}"],
        )

    def test_epc_task_start_adds_its_worktree_beside_one_git_named_alike(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x-app-1.1", cwd=ws)
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        task = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=task), "task/feat/x/app-1.1")
        other = ws / "feat/x-app-1.1" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=other), "feat/x-app-1.1")

    def test_epc_feature_start_takes_a_name_freed_by_a_renamed_branch_and_moved_folder(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.epc("feature", "start", "feat/x", cwd=ws)
        git("branch", "-m", "feat/x", "feat/y", cwd=primary)
        (ws / "feat/y").mkdir()
        git("worktree", "move", ws / "feat/x" / "app", ws / "feat/y" / "app", cwd=primary)
        self.epc("feature", "start", "feat/x", cwd=ws)
        for branch in ("feat/x", "feat/y"):
            self.assertEqual(git("branch", "--show-current", cwd=ws / branch / "app"), branch)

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

    def test_epc_feature_start_without_repo_takes_the_repo_holding_the_current_directory_and_refuses_at_the_root_of_a_workspace_of_several_repos(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", cwd=ws / "main" / "lib")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "lib"), "feat/x")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "")
        self.assertEqual(
            self.refused("feat/y", cwd=ws),
            "epc feature start: outside a checkout, give --repo <name>, one of app, lib\n",
        )
        self.assertFalse((ws / "feat/y").exists())

    def test_epc_feature_start_refuses_an_existing_branch_checked_out_in_another_worktree_before_adding_any(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        lib = ws / "main" / "lib"
        git("branch", "feat/x", cwd=lib)
        git(
            "worktree",
            "add",
            "-q",
            ws / "feat/y" / "lib",
            "feat/x",
            cwd=lib,
        )
        stderr = self.refused("feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
        self.assertIn(f"feat/x of lib has its worktree at {ws / 'feat/y' / 'lib'}", stderr)
        self.assertIn(f"worktree move {ws / 'feat/y' / 'lib'} {ws / 'feat/x' / 'lib'}`", stderr)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_feature_start_of_an_existing_branch_writes_a_base_it_lacks_and_refuses_another_base(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        epc_branch(primary, "feat/x")
        self.epc("feature", "start", "feat/x", "--base", "main", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "main")
        epc_branch(primary, "feat/y")
        git("config", "branch.feat/y.epicycleBase", "feat/x", cwd=primary)
        self.assertEqual(
            self.refused("feat/y", "--base", "main", cwd=ws),
            "epc feature start: feat/y of app already has the base feat/x\n",
        )
        self.assertFalse((ws / "feat/y").exists())

    def test_a_later_epc_feature_start_of_another_repo_takes_the_features_base(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        self.epc("feature", "start", "feat/y", "--repo", "app", "--base", "feat/x", cwd=ws)
        self.epc("feature", "start", "feat/y", "--repo", "lib", cwd=ws)
        self.epc("feature", "start", "feat/x", "--repo", "lib", cwd=ws)
        lib = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", lib), "main")
        # lib held no feat/x when feat/y joined it: its base is the default branch.
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", lib), "main")

    def test_epc_feature_start_skips_a_repo_whose_feature_worktree_is_already_on_the_branch_unless_base_names_another(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        head = self.head("HEAD", ws / "feat/x" / "app")
        result = self.epc("feature", "start", "feat/x", "--repo", "app,lib", cwd=ws)
        self.assertIn(f"epc: {ws / 'feat/x' / 'app'} is on feat/x already\n", result.stdout)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "lib"), "feat/x")
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), head)
        for args in ((), ("--base", "main")):
            with self.subTest(args=args):
                result = self.epc("feature", "start", "feat/x", "--repo", "app", *args, cwd=ws)
                self.assertEqual(
                    result.stdout, f"epc: {ws / 'feat/x' / 'app'} is on feat/x already\n"
                )
        git("branch", "feat/w", cwd=ws / "main" / "app")
        self.assertEqual(
            self.refused("feat/x", "--repo", "app", "--base", "feat/w", cwd=ws),
            f"epc feature start: feat/x of app is checked out in {ws / 'feat/x' / 'app'}\n",
        )

    def test_epc_feature_start_starts_a_new_branch_from_its_own_repos_default_branch_beside_another_repos_held_base(
        self,
    ) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")
        tip = self.push_commit("lib", "develop", "develop.txt")
        run("git", "symbolic-ref", "HEAD", "refs/heads/develop", cwd=lib)
        self.epc("repo", "add", lib, cwd=ws)
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        self.epc("feature", "start", "feat/x", "--repo", "lib", cwd=ws)
        primary = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/x.epicycleBase", primary), "develop")
        self.assertEqual(self.head("feat/x", primary), tip)
        self.push_commit("app", "feat/w")
        self.epc("feature", "start", "feat/y", "--repo", "app", "--base", "feat/w", cwd=ws)
        git("branch", "feat/w", cwd=primary)
        self.epc("feature", "start", "feat/y", "--repo", "lib", cwd=ws)
        self.assertEqual(self.branch_config("branch.feat/y.epicycleBase", primary), "develop")
        self.assertEqual(self.head("feat/y", primary), tip)

    def test_epc_feature_start_base_starts_from_origins_branch_of_that_name(self) -> None:
        ws = self.workspace("app")
        tip = self.push_commit("app")
        self.epc("feature", "start", "feat/x", "--base", "main", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), tip)
        self.assertNotEqual(self.head("main", ws / "main" / "app"), tip)

    def test_epc_feature_start_takes_a_base_branch_only_origin_holds(self) -> None:
        ws = self.workspace("app", "lib")
        tip = self.push_commit("lib", "feat/w")
        self.epc("feature", "start", "feat/z", "--repo", "lib", "--base", "feat/w", cwd=ws)
        lib = ws / "main" / "lib"
        self.assertEqual(self.branch_config("branch.feat/z.epicycleBase", lib), "feat/w")
        self.assertEqual(self.head("feat/z", lib), tip)

    def test_epc_feature_start_starts_a_stacked_feature_from_its_local_parent_ahead_of_origin(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.push_commit("app", "feat/w")
        primary = ws / "main" / "app"
        git("fetch", "-q", "origin", cwd=primary)
        git("branch", "feat/w", "origin/feat/w", cwd=primary)
        git(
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
            "commit",
            "-qm",
            "feat: local",
            cwd=ws / "feat/w" / "app",
        )
        self.epc("feature", "start", "feat/y", "--base", "feat/w", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/y" / "app"), self.head("feat/w", primary))

    def refused_untouched(self, branch: str, ws: Path) -> str:
        """The refusal of epc feature start, having made no branch, worktree or folder."""

        def state() -> tuple[object, ...]:
            paths = sorted(p for p in ws.rglob("*") if ".git" not in p.parts)
            listed = git("worktree", "list", cwd=ws / "main" / "app")
            return self.branches(ws), listed, paths

        before = state()
        refused = self.refused(branch, cwd=ws)
        self.assertEqual(state(), before)
        return refused

    def test_epc_feature_start_refuses_a_branch_folder_that_nests_with_another_matches_it_ignoring_case_or_is_under_main(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/a", cwd=ws)
        self.take_pushed(ws, "fix/deep/b")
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

    def test_epc_feature_start_refuses_a_branch_folder_where_the_root_holds_a_checkout_a_file_or_a_symlink(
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

    def test_epc_feature_start_names_the_added_checkout_whose_epicycle_json_the_kit_refuses_and_keeps_it(
        self,
    ) -> None:
        ws, feature = self.feature()
        (feature / "epicycle.json").write_text("{")
        git(
            *HOOKLESS,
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

    def test_epc_feature_start_prints_a_failed_fetch_on_one_line(self) -> None:
        ws, missing = self.workspace("app"), self.dir / "missing.git"
        git("remote", "set-url", "origin", str(missing), cwd=ws / "main" / "app")
        refused = self.refused_untouched("feat/x", ws)
        self.assertEqual(len(refused.splitlines()), 1, refused)
        self.assertIn(str(missing), refused)

    def test_epc_feature_start_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        self.assertEqual(
            self.refused("feat/x", cwd=self.outside),
            "epc feature start: not in a workspace; run `epc setup`\n",
        )

    def test_epc_feature_start_on_a_feature_whose_epicycle_json_holds_a_check_gives_no_warning(
        self,
    ) -> None:
        ws, feature, checkout = self.plain_task()
        (checkout / "epicycle.json").write_text(json.dumps({"check": "true"}))
        git("add", "epicycle.json", cwd=checkout)
        git("commit", "-qm", "feat: take epicycle", cwd=checkout)
        self.epc("task", "finish", "plain#1.1", "feat/x", "-m", "feat: take epicycle", cwd=ws)
        result = self.epc("task", "start", "plain#1.2", "feat/x", cwd=ws)
        self.assertEqual(result.stderr, "")
        self.assertTrue(
            (ws / ".tasks" / "feat/x" / "plain-1.2" / "plain" / "epicycle.json").is_file()
        )


class FeatureTakeTest(WorktreeTestCase):
    def take(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.epc("feature", "take", "feat/x", *args, cwd=self.ws)

    def test_epc_feature_take_fast_forwards_a_local_feature_branch_origins_holds_ahead(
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

    def test_epc_feature_take_refuses_a_local_branch_it_did_not_start_holding_commits_origins_lacks(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        local = git("commit-tree", "main^{tree}", "-p", "main", "-m", "feat: local", cwd=primary)
        git("branch", "feat/x", local, cwd=primary)
        self.push_commit("app", "feat/x")
        stderr = self.refused("feat/x", cwd=ws, action="take")
        self.assertIn(" 1 of its commits ", stderr)
        self.assertIn(f"`git -C {primary} branch -D feat/x`", stderr)
        self.assertIn("`epc feature take feat/x`", stderr)
        self.assertEqual(self.head("feat/x", primary), local)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_feature_take_fast_forwards_the_feature_worktree_a_stale_branch_has_checked_out(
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

    def test_epc_feature_take_keeps_a_local_feature_branch_ahead_of_origins(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.commit(feature, "ahead.txt")
        head = self.head("HEAD", feature)
        out = self.take().stdout
        self.assertEqual(out, f"epc: {feature} is on feat/x already\n")
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_feature_take_refuses_a_local_feature_branch_diverged_from_origins_naming_the_commits_origin_lacks_and_the_fix(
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
            self.refused("feat/x", cwd=ws, action="take"),
            f"epc feature take: feat/x and origin/feat/x diverged: feat/x has {head[:12]}, which "
            f"origin/feat/x does not have; ask the user to run `git -C {primary} "
            f"branch feat/x-local feat/x` to keep them, then `git -C {feature} reset --keep origin/feat/x` "
            "to move feat/x back; their changes "
            "come back through a task\n",
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_feature_take_refuses_a_local_branch_without_a_worktree_diverged_from_origins_naming_its_move_in_the_primary(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        local = git("commit-tree", "main^{tree}", "-p", "main", "-m", "feat: local", cwd=primary)
        epc_branch(primary, "feat/x", local)
        self.push_commit("app", "feat/x")
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="take"),
            f"epc feature take: feat/x and origin/feat/x diverged: feat/x has {local[:12]}, which "
            f"origin/feat/x does not have; ask the user to run `git -C {primary} "
            f"branch feat/x-local feat/x` to keep them, then `git -C {primary} branch -f feat/x "
            "origin/feat/x` to move feat/x back; their changes come back through a task\n",
        )
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_feature_take_refuses_to_fast_forward_a_feature_worktree_holding_uncommitted_changes(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.publish(feature)
        self.advance()
        head = self.head("HEAD", feature)
        (feature / "draft.txt").write_text("draft\n")
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="take"),
            f"epc feature take: {feature} has uncommitted changes; ask the user to move or discard the changes: draft.txt\n",
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_epc_feature_take_refuses_a_branch_sharing_no_commit_with_its_base_naming_base(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        root = git("commit-tree", "main^{tree}", "-m", "feat: unrelated", cwd=primary)
        git("push", "-q", "origin", f"{root}:refs/heads/feat/x", cwd=primary)
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="take"),
            "epc feature take: origin/feat/x shares no commit with its base main; run "
            "`epc feature take feat/x --base <branch>`, naming the base it started from\n",
        )
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_feature_take_starts_the_branch_in_a_chosen_repo_whose_origin_lacks_it(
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

    def test_epc_feature_take_refuses_a_branch_no_chosen_repos_origin_holds_adding_nothing(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        before = sorted(ws.iterdir())
        self.assertEqual(
            self.refused("feat/x", "--repo", "app,lib", cwd=ws, action="take"),
            "epc feature take: feat/x is not on origin in app, lib; run "
            "`epc feature start feat/x --repo app,lib`\n",
        )
        self.assertEqual(sorted(ws.iterdir()), before)
        self.assertEqual(self.branches(ws), ["main"])


class FeatureStartItemTest(WorktreeTestCase):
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
        self.host.issue("example/app", 11, "alice", title="`feat/w`: the base")
        self.epc("feature", "start", "feat/w", cwd=ws)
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

    def test_epc_feature_start_12_adds_the_worktree_of_the_branch_its_title_names_at_the_base_its_base_line_names(
        self,
    ) -> None:
        ws, tip = self.based()
        self.epc("feature", "start", "12", cwd=ws)
        feature = ws / "feat/x" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.head("HEAD", feature), tip)
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleBase", ws / "main" / "app"), "feat/w"
        )

    def test_epc_feature_start_refuses_a_new_branch_with_two_slashes_and_posts_nothing(
        self,
    ) -> None:
        ws = self.hosted("app")
        before = self.folders(ws)
        stderr = self.refused("feat/ui/button", "--title", "A button", cwd=ws)
        self.assertIn("feat/ui/button", stderr)
        self.assertIn("<type>/<slug>", stderr)
        self.assertEqual(self.folders(ws), before)
        self.assertFalse(self.host.issues.get("example/app"))

    def test_epc_feature_start_run_again_writes_the_base_line_a_stopped_run_left_out(self) -> None:
        ws = self.hosted("app")
        for branch, base in (("feat/w", "main"), ("feat/x", "feat/w")):
            self.epc("feature", "start", branch, "--base", base, "--title", "a feature", cwd=ws)
        for number in list(self.host.issues["example/app"]):
            del self.host.issues["example/app"][number]
            del self.host.answers[f"/repos/example/app/issues/{number}"]
        self.host.issue("example/app", 12, "alice", title="`feat/x`: a feature", body="Text")
        self.epc("feature", "start", "feat/x", "--base", "feat/w", cwd=ws)
        body = self.host.answers["/repos/example/app/issues/12"]["body"]
        self.assertIn("- Base: `feat/w`", body)

    def test_epc_feature_start_of_an_item_refuses_each_unusable_item_adding_no_worktree(
        self,
    ) -> None:
        ws = self.hosted("app")
        self.host.issue("example/app", 11, "alice", title="`feat/x`: a feature")
        self.host.issue("example/app", 12, "alice", title="`feat/x`: a feature", state="closed")
        self.host.pull("example/app", 13, "alice", head="feat/x", body="- Closes #11")
        self.host.pull("example/app", 14, "alice", head="feat/z")
        self.host.issue("example/app", 15, "mallory", title="`feat/x`: a feature")
        self.host.issue("example/app", 16, "alice", title="A plain issue")
        before = self.folders(ws)
        for item, shown, said in (
            (
                "16",
                "an issue whose title names no branch",
                "`gh api -X PATCH repos/example/app/issues/16 -f title='`<type>/<slug>`: <summary>'`",
            ),
            (
                "12",
                "a closed issue",
                "`gh api -X PATCH repos/example/app/issues/12 -f state=open`",
            ),
            ("13", "a PR closing an issue", "`epc feature start 11`"),
            (
                "14",
                "a PR naming no issue",
                "`epc feature take feat/z --title <title>`",
            ),
            (
                "15",
                "an issue of an author outside the core trust level",
                "example/app#15 issue open mallory",
            ),
            (
                "99",
                "an issue the host lacks, naming the qualified form",
                "`epc feature start <owner>/<repo>#99`",
            ),
            (
                "example/other#12",
                "a repo the workspace lacks",
                "`epc repo add <url>`",
            ),
        ):
            with self.subTest(shown):
                self.assertIn(said, self.refused(item, cwd=ws))
                self.assertEqual(self.folders(ws), before)

    def test_epc_feature_start_12_base_main_refuses_where_the_base_line_names_another_base(
        self,
    ) -> None:
        ws, _ = self.based()
        self.assertEqual(
            self.refused("12", "--base", "main", cwd=ws),
            "epc feature start: the base of example/app#12 is feat/w; pass --base feat/w\n",
        )
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_feature_start_of_an_item_in_a_several_repo_workspace_refuses_with_a_fix_epc_takes(
        self,
    ) -> None:
        ws = self.hosted("app", "lib")
        app = ws / "main" / "app"
        self.host.issue("example/app", 11, "alice", title="`feat/x`: a feature")
        self.host.issue("example/app", 12, "alice", title="`feat/y`: a feature")
        self.host.issue("example/lib", 12, "alice", title="`feat/x`: a feature")
        self.host.pull("example/app", 13, "alice", head="feat/x", body="- Closes #11")
        self.host.pull("example/lib", 13, "alice", head="feat/x")
        self.host.pull("example/lib", 14, "alice", head="feat/z")
        before = self.folders(ws)
        unnamed = "`epc feature take feat/z --repo lib --title <title>`"
        for shown, args, cwd, said in (
            (
                "an issue of the checkout's repo with --repo naming another",
                ("12", "--repo", "lib"),
                app,
                "12 names example/app#12 of this checkout's repo app, and --repo names "
                "lib; leave `--repo` out, or name an issue of lib",
            ),
            (
                "two repo names",
                ("12", "--repo", "app,lib"),
                ws,
                "pass one repo to --repo, not app,lib",
            ),
            (
                "an empty repo name",
                ("12", "--repo", "lib,"),
                ws,
                "--repo has an empty name in lib,",
            ),
            (
                "a PR under --repo that closes an issue",
                ("13", "--repo", "lib"),
                ws,
                "example/lib#13 is a PR; run `epc feature start 'example/lib#12'`",
            ),
            (
                "a PR under --repo that names no issue",
                ("14", "--repo", "lib"),
                ws,
                unnamed,
            ),
            (
                "a qualified PR that closes an issue",
                ("example/lib#13",),
                app,
                "example/lib#13 is a PR; run `epc feature start 'example/lib#12'`",
            ),
            (
                "a PR's URL that names no issue",
                ("https://github.com/example/lib/pull/14",),
                app,
                unnamed,
            ),
        ):
            with self.subTest(shown):
                self.assertIn(said, self.refused(*args, cwd=cwd))
                self.assertEqual(self.folders(ws), before)
        with self.subTest("each fix naming an item reaches epc with it through sh -c"):
            stub = self.dir / "stub"
            stub.mkdir()
            (stub / "epc").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            (stub / "epc").chmod(0o755)
            env = dict(self.env, PATH=f"{stub}:{self.env['PATH']}")
            fixes = []
            for args in (("13",), ("example/lib#13",)):
                fixes += re.findall(r"epc feature start [^\s,;`]+", self.refused(*args, cwd=app))
            self.assertEqual(
                fixes,
                [
                    "epc feature start 11",
                    "epc feature start 'example/lib#12'",
                ],
            )
            for fix in fixes:
                with self.subTest(fix=fix):
                    self.assertEqual(
                        run("sh", "-c", fix, cwd=ws, env=env).stdout.split(), shlex.split(fix)[1:]
                    )
            self.assertEqual(self.folders(ws), before)

    def test_epc_feature_start_owner_repo_12_adds_the_worktree_in_the_repo_whose_origin_is_owner_repo(
        self,
    ) -> None:
        ws = self.hosted("app", "lib")
        self.host.issue("example/lib", 12, "alice", title="`feat/x`: a feature")
        self.epc("feature", "start", "example/lib#12", cwd=ws / "main" / "app")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "lib"), "feat/x")
        self.assertEqual(
            git("rev-parse", "--abbrev-ref", "HEAD", cwd=ws / "feat/x" / "app"), "HEAD"
        )

    def test_each_command_named_for_an_item_keeps_the_callers_flags_and_start_or_take(
        self,
    ) -> None:
        ws = self.hosted("app", "lib")
        self.host.issue("example/lib", 12, "alice", title="`feat/x`: a feature")
        self.host.pull("example/lib", 13, "alice", head="feat/x")
        self.host.pull("example/lib", 14, "alice", head="feat/z", state="closed")
        flags = "--base main --peers none"
        for args, said in (
            (
                ("take", "13", "--repo", "lib"),
                f"epc feature take 'example/lib#12' {flags}",
            ),
            (("start", "example/lib#13"), f"epc feature start 'example/lib#12' {flags}"),
            (("take", "99", "--repo", "lib"), f"epc feature take <owner>/<repo>#99 {flags}"),
            (("start", "14", "--repo", "lib"), f"epc feature start <issue> --repo lib {flags}"),
        ):
            with self.subTest(args=args):
                run = self.epc("feature", *args, *flags.split(), cwd=ws, check=False)
                self.assertIn(f"run `{said}`", run.stderr)
        with self.subTest("a bare number"):
            run = self.epc(
                "feature", "take", "13", *flags.split(), cwd=ws / "main" / "lib", check=False
            )
            self.assertIn(f"run `epc feature take 12 --repo lib {flags}`", run.stderr)
        with self.subTest("an origin without a provider"):
            data = json.loads((ws / "epicycle.json").read_text())
            data["repos"]["lib"]["remotes"]["origin"] = (
                "https://git.example.invalid/example/lib.git"
            )
            (ws / "epicycle.json").write_text(json.dumps(data))
            run = self.epc("feature", "take", "12", "--repo", "lib", cwd=ws, check=False)
            self.assertIn("run `epc feature take <branch> --repo lib`", run.stderr)

    def test_epc_feature_take_gives_a_taken_branch_the_base_its_feature_issues_base_line_names_the_merge_base_with_that_base_as_its_start_commit_and_origins_branch_as_its_upstream(
        self,
    ) -> None:
        ws, tip = self.based()
        primary = ws / "main" / "app"
        taken = git(
            "commit-tree", "feat/w^{tree}", "-p", "feat/w", "-m", "feat: taken work", cwd=primary
        )
        git("push", "-q", "origin", f"{taken}:refs/heads/feat/x", cwd=primary)
        git(
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "feat: more base",
            cwd=ws / "feat/w" / "app",
        )
        self.epc("feature", "take", "feat/x", cwd=ws)
        self.assertEqual(self.head("HEAD", ws / "feat/x" / "app"), taken)
        for key, value in (
            ("epicycleBase", "feat/w"),
            ("epicycleStart", tip),
            ("remote", "origin"),
            ("merge", "refs/heads/feat/x"),
        ):
            with self.subTest(key=key):
                self.assertEqual(self.branch_config(f"branch.feat/x.{key}", primary), value)

    def test_epc_feature_start_feat_x_reads_the_base_line_of_feat_xs_open_feature_issue(
        self,
    ) -> None:
        ws, tip = self.based()
        self.epc("feature", "start", "feat/x", cwd=ws)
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

    def test_epc_feature_start_in_a_several_repo_workspace_puts_each_unnamed_repo_in_the_feature_folder_detached_at_origins_default_branch_locked_with_the_reason_epicycle_peer_and_runs_its_setup(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        tips = {repo: self.push_commit(repo) for repo in ("lib", "docs")}
        self.log.unlink()
        out = self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws).stdout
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
        self.epc("feature", "start", "feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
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

    def test_epc_feature_take_takes_a_branch_patch_1_that_origin_holds_into_a_clean_peer_tracking_it(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.push_commit("app", "patch-1")
        tip = self.push_commit("lib", "patch-1")
        self.epc("feature", "take", "patch-1", "--repo", "app", cwd=ws)
        lib = ws / "patch-1" / "lib"
        out = self.epc("feature", "take", "patch-1", "--repo", "lib", cwd=ws).stdout
        self.assertIn(f"epc: put the peer {lib} on patch-1 from origin/patch-1", out)
        self.assertEqual(git("branch", "--show-current", cwd=lib), "patch-1")
        self.assertEqual(self.head("HEAD", lib), tip)
        self.assertIsNone(self.peer_lock(lib))
        self.assertEqual(self.branch_config("branch.patch-1.remote", lib), "origin")
        self.assertEqual(self.branch_config("branch.patch-1.merge", lib), "refs/heads/patch-1")

    def test_epc_feature_start_puts_a_clean_peer_on_the_features_branch_and_unlocks_it(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        lib = ws / "feat/x" / "lib"
        (lib / "draft.txt").write_text("draft\n")
        self.assertEqual(
            self.refused("feat/x", "--repo", "lib", cwd=ws),
            f"epc feature start: the peer {lib} has uncommitted changes; ask the user to discard the changes: draft.txt\n",
        )
        (lib / "draft.txt").unlink()
        out = self.epc("feature", "start", "feat/x", "--repo", "lib", cwd=ws).stdout
        self.assertIn(f"epc: put the peer {lib} on the new branch feat/x from main", out)
        self.assertEqual(git("branch", "--show-current", cwd=lib), "feat/x")
        self.assertIsNone(self.peer_lock(lib))
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleBase", ws / "main" / "lib"), "main"
        )
        self.assertEqual(git("status", "--porcelain", cwd=lib), "")

    def test_epc_feature_start_and_remove_refuse_a_peer_holding_work_of_its_own(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        lib = ws / "feat/x" / "lib"

        def kept() -> None:
            self.assertEqual(self.peer_lock(lib), "epicycle peer")
            self.assertTrue((ws / "feat/x" / "app").is_dir())

        with self.subTest("uncommitted changes, which the user discards"):
            (lib / "draft.txt").write_text("draft\n")
            refusal = f"the peer {lib} has uncommitted changes; ask the user to discard the changes: draft.txt\n"
            self.assertIn(refusal, self.refused("feat/x", cwd=ws, action="remove"))
            self.assertEqual(
                self.refused("feat/x", "--repo", "lib", cwd=ws), f"epc feature start: {refusal}"
            )
            self.assertTrue((lib / "draft.txt").exists())
            kept()
        (lib / "draft.txt").unlink()
        self.commit(lib)
        head = self.head("HEAD", lib)
        with self.subTest("commits no branch holds, on add, naming git branch"):
            self.assertEqual(
                self.refused("feat/x", "--repo", "lib", cwd=ws),
                f"epc feature start: the peer {lib} has commits that are on no branch; run "
                f"`git -C {lib} branch <name>`\n",
            )
            self.assertEqual(self.head("HEAD", lib), head)
            kept()
        with self.subTest("commits no branch holds, on remove"):
            self.assertIn(
                f"the peer {lib} has commits that are on no branch",
                self.refused("feat/x", cwd=ws, action="remove"),
            )
            self.assertEqual(self.head("HEAD", lib), head)
            kept()

    def test_epc_feature_start_peers_refuses_a_choice_other_than_the_one_the_feature_holds(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        self.assertEqual(
            self.refused("feat/x", "--repo", "lib", "--peers", "none", cwd=ws),
            "epc feature start: feat/x of app already uses the default peers, every repo\n",
        )
        self.assertEqual(self.peer_lock(ws / "feat/x" / "lib"), "epicycle peer")
        self.epc("feature", "start", "feat/y", "--repo", "app", "--peers", "none", cwd=ws)
        self.epc("feature", "start", "feat/y", "--repo", "lib", cwd=ws)
        self.assertEqual(
            self.branch_config("branch.feat/y.epicyclePeers", ws / "main" / "lib"), "none"
        )
        self.epc("feature", "start", "feat/y", "--repo", "docs", "--peers", "none", cwd=ws)

    def test_epc_feature_start_peers_fills_the_folder_with_the_named_peers_alone_writes_the_choice_to_the_branch_config_and_its_task_folders_follow(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "docs")
        self.epc("feature", "start", "feat/x", "--repo", "app", "--peers", "lib", cwd=ws)
        self.assertEqual(sorted(p.name for p in (ws / "feat/x").iterdir()), ["app", "lib"])
        self.assertEqual(
            self.branch_config("branch.feat/x.epicyclePeers", ws / "main" / "app"), "lib"
        )
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.assertEqual(
            sorted(p.name for p in (ws / ".tasks" / "feat/x" / "app-1.1").iterdir()), ["app", "lib"]
        )
        self.epc("feature", "start", "feat/y", "--repo", "app", "--peers", "none", cwd=ws)
        self.assertEqual(sorted(p.name for p in (ws / "feat/y").iterdir()), ["app"])
        self.assertEqual(
            self.branch_config("branch.feat/y.epicyclePeers", ws / "main" / "app"), "none"
        )

    def test_epc_repo_add_gives_each_open_folder_made_with_the_default_a_peer_of_the_new_repo_and_leaves_a_folder_made_with_peers_none_as_it_is(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.epc("feature", "start", "feat/y", "--peers", "none", cwd=ws)
        self.epc("feature", "start", "feat/z", cwd=ws)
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
        self.epc("feature", "start", "feat/x", cwd=ws)
        result = self.epc("repo", "add", self.remote("lib", setup="exit 3"), cwd=ws, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"checkout.setup exited 3 in {ws / 'main' / 'lib'}", result.stderr)
        held = layout.read_mark(self.peer_lock(ws / "feat/x" / "lib"))
        self.assertTrue(held.peer and held.unfinished, held)

    def test_epc_repo_add_writes_the_kits_hooks_of_every_new_repo_when_a_setup_fails(self) -> None:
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
                self.assertEqual(hooks.problems(ws / "main" / repo), [])
                self.assertIn(f"@main/{repo}/AGENTS.md", (ws / "AGENTS.md").read_text())

    def test_epc_worktree_remove_unlocks_and_removes_a_feature_folders_peers_after_their_teardown(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        self.log.unlink()
        out = self.epc("worktree", "remove", "feat/x", cwd=ws).stdout
        peer = ws / "feat/x" / "lib"
        self.assertIn(f"epc: removed the peer {peer}", out)
        self.assertIn(f"teardown {peer}", self.log.read_text().splitlines())
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(
            git("worktree", "list", "--porcelain", cwd=ws / "main" / "lib").count("worktree "), 1
        )

    def test_epc_feature_start_in_a_repo_without_a_check_warns_and_adds_the_worktree(self) -> None:
        ws = self.workspace("app")
        self.epc("repo", "add", self.remote("plain", own_config=False), cwd=ws)
        result = self.epc("feature", "start", "feat/x", "--repo", "plain", cwd=ws)
        (line,) = unannounced(result.stderr)
        self.assertRegex(
            line, r"\Aepc: warning: plain has no check; .* the workspace's entry for plain\b"
        )
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "plain"), "feat/x")
        self.assertEqual(self.peer_lock(ws / "feat/x" / "app"), "epicycle peer")


class RunGitTest(unittest.TestCase):
    def test_git_has_the_kits_settings_and_asks_no_password_of_an_agent_or_for_ls_remote(
        self,
    ) -> None:
        folder = Path(tempfile.mkdtemp(dir=tmp()))
        stub = folder / "git"
        stub.write_text('#!/bin/sh\necho "prompt=$GIT_TERMINAL_PROMPT $*"\n')
        stub.chmod(0o755)
        agent = ("EPICYCLE_AGENT", "CLAUDE_CODE_CHILD_SESSION", "GIT_TERMINAL_PROMPT")
        person = {name: value for name, value in ENV.items() if name not in agent}
        person["PATH"] = f"{folder}{os.pathsep}{person['PATH']}"
        settings = (
            "-c http.lowSpeedLimit=1 -c http.lowSpeedTime=60 "
            "-c log.showSignature=false -c fetch.recurseSubmodules=false"
        )
        follow = " -c remote.origin.followRemoteHEAD=always"
        for session, prompt in (
            ({}, ""),
            ({"EPICYCLE_AGENT": "1"}, "0"),
            ({"CLAUDE_CODE_CHILD_SESSION": "1"}, "0"),
        ):
            for command, added, asked in (
                ("fetch origin", follow, prompt),
                ("fetch origin main", "", prompt),
                ("ls-remote url", "", "0"),
                ("clone url", "", prompt),
                ("remote set-head origin --auto", "", prompt),
            ):
                with (
                    self.subTest(session=session, command=command),
                    mock.patch.dict(os.environ, {**person, **session}, clear=True),
                ):
                    out = run_git(command.split(), folder).stdout
                    self.assertEqual(out, f"prompt={asked} {settings}{added} {command}\n")


class WorktreeRemoveTest(WorktreeTestCase):
    def test_epc_worktree_remove_runs_teardown_then_removes_a_feature_worktree_and_its_merged_branch(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        git(*HOOKLESS, "push", "-q", "origin", "HEAD:main", cwd=feature)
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
        git("commit", "-qm", "feat: land task 1", cwd=task)
        git("merge", "-q", "--ff-only", self.head("HEAD", task), cwd=feature)
        self.epc("worktree", "remove", "app#1.1", cwd=feature)
        self.assertEqual(self.log.read_text().splitlines(), [f"teardown {task}"])
        self.assertFalse((ws / ".tasks").exists())
        self.assertEqual(self.branches(ws), ["feat/x", "main"])
        self.assertTrue(feature.is_dir())

    def test_epc_worktree_remove_names_the_command_for_a_task_branch_or_a_listed_path(
        self,
    ) -> None:
        ws, feature, task = self.task()
        merge = ws / ".tasks" / "feat/x" / "merge" / "app"
        git("worktree", "add", "-q", "--detach", merge, cwd=feature)
        for name, step in (
            ("task/feat/x/app-1.1", "epc worktree remove app#1.1"),
            (".tasks/feat/x/app-1.1/app", "epc worktree remove app#1.1"),
            ("feat/x/app/", "epc worktree remove feat/x"),
            ("task/feat/x/merge", "epc feature merge --abort feat/x"),
            (".tasks/feat/x/merge/app", "epc feature merge --abort feat/x"),
        ):
            with self.subTest(name=name):
                self.assertIn(f"run `{step}`", self.refused(name, cwd=ws, action="remove"))
        for name in ("feat/none/app", "main/app", str(feature)):
            with self.subTest(name=name):
                self.assertNotIn("run `epc", self.refused(name, cwd=ws, action="remove"))
        self.assertTrue(task.is_dir() and feature.is_dir())
        git("worktree", "remove", merge, cwd=feature)
        shutil.rmtree(merge.parent)
        self.take_pushed(ws, "feat/y/app")
        self.epc("worktree", "remove", "feat/y/app", cwd=ws)
        self.assertFalse((ws / "feat/y").exists())
        git("merge", "-q", "--ff-only", self.head("HEAD", task), cwd=feature)
        git(*HOOKLESS, "push", "-q", "origin", "HEAD:main", cwd=feature)
        self.epc("worktree", "remove", "app#1.1", cwd=ws)
        self.epc("worktree", "remove", "feat/x/", cwd=ws)
        self.assertFalse((ws / "feat/x").exists())

    def test_a_switched_feature_folder_gets_one_step_from_list_remove_and_start(self) -> None:
        ws, feature = self.feature()
        git("switch", "-q", "-c", "feat/other", cwd=feature)
        step = f"ask the user to run `git -C {feature} switch feat/x`"
        self.assertIn(step, self.epc("worktree", "list", cwd=ws).stdout)
        self.assertIn(step, self.refused("feat/x", cwd=ws, action="remove"))
        self.assertIn(step, self.refused("feat/x", "--repo", "app", cwd=ws))
        primary = ws / "main" / "app"
        git("switch", "-q", "feat/x", cwd=primary)
        for said in (
            self.epc("worktree", "list", cwd=ws).stdout,
            self.refused("feat/x", cwd=ws, action="remove"),
        ):
            self.assertIn(f"once {primary} is off feat/x, {step}", said)
        git("switch", "-q", "main", cwd=primary)
        git("worktree", "add", "-q", self.dir / "away", "feat/x", cwd=primary)
        shutil.rmtree(self.dir / "away")
        said = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(f"run `epc doctor`, then {step}", said)
        git("worktree", "prune", cwd=primary)
        shutil.rmtree(feature)
        said = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn("feat/other", said)
        self.assertNotIn(" switch ", said)
        said = self.refused("feat/x", "--repo", "app", cwd=ws)
        self.assertIn(f"worktree remove {feature}", said)

    def test_epc_worktree_remove_removes_a_feature_named_as_its_repo_whose_branch_is_gone(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "fix/app", cwd=ws)
        git("switch", "-q", "--detach", cwd=ws / "fix/app" / "app")
        git("branch", "-D", "fix/app", cwd=ws / "main" / "app")
        self.epc("worktree", "remove", "fix/app", cwd=ws)
        self.assertFalse((ws / "fix/app").exists())

    def test_epc_worktree_remove_names_no_switch_to_a_branch_that_is_gone(self) -> None:
        ws, feature = self.feature()
        git("branch", "-m", "feat/x", "feat/renamed", cwd=feature)
        said = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn("feat/renamed", said)
        self.assertNotIn(" switch ", said)

    def test_epc_worktree_remove_keeps_a_worktree_whose_teardown_fails(self) -> None:
        self.epc("clone", self.remote("app", teardown="exit 3"), "--dir", "ws", cwd=self.outside)
        ws, feature = self.feature()
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(
            f"checkout.teardown exited 3 in {feature}: exit 3; the worktree stays", stderr
        )
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_a_commit_made_during_the_teardown_keeps_the_worktree_and_its_branch(self) -> None:
        late = "echo late >late.txt; git add late.txt; git commit -qm 'feat: late'"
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

    def feature_in_another_case(self, *args: str) -> tuple[Path, Path]:
        """As feature gives, on a disk where Feat/X is its folder too."""
        ws, feature = self.feature("feat/x", *args)
        if not (ws / "Feat/X").exists():
            self.skipTest("this disk tells names in another case apart")
        return ws, feature

    def test_epc_worktree_remove_of_a_branch_in_another_case_names_the_branch_checked_out(
        self,
    ) -> None:
        ws, feature = self.feature_in_another_case()
        said = self.refused("Feat/X/app", cwd=ws, action="remove")
        self.assertIn("run `epc worktree remove Feat/X`", said)
        stderr = self.refused("Feat/X", cwd=ws, action="remove")
        self.assertIn("Feat/X/app has feat/x checked out", stderr)
        self.assertNotIn("delete", stderr)
        self.assertTrue(feature.is_dir())
        self.assertIn("feat/x", self.branches(ws))

    def test_epc_worktree_remove_keeps_a_detached_feature_and_its_peer_named_in_another_case(
        self,
    ) -> None:
        self.workspace("app", "lib")
        ws, feature = self.feature_in_another_case("--repo", "app")
        git("switch", "-q", "--detach", cwd=feature)
        stderr = self.refused("Feat/X", cwd=ws, action="remove")
        for path in (feature, feature.parent / "lib"):
            self.assertIn(f"as {path}; ", stderr)
            self.assertTrue(path.is_dir())
        self.assertNotIn("branch -D", stderr)
        self.assertFalse(self.log.exists())
        self.assertIn("feat/x", self.branches(ws))

    def test_a_worktree_the_user_locks_during_the_teardown_stays(self) -> None:
        ws, feature = self.feature()
        self.env["KIT_TEST_TEARDOWN"] = 'git worktree lock --reason usb "$PWD"'
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(f'{feature} is locked (reason: "usb")', stderr)
        self.assertTrue((feature / "README.md").is_file())
        self.assertIn("feat/x", self.branches(ws))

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
            self.refused("feat/x", cwd=ws, action="remove"), f"{feature} has .*draft.txt"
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
            f"epc worktree remove: {feature} has uncommitted changes; ask the user to move or discard "
            f"the changes: README.md, draft.txt\n",
        )
        self.assertTrue((feature / "draft.txt").exists())
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_refuses_a_feature_branch_holding_unmerged_commits(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="remove"),
            "epc worktree remove: feat/x of app has commits that are not on origin/main; "
            "the folder stays until they are merged\n",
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
            "origin/main or its base feat/x", self.refused("feat/y", cwd=ws, action="remove")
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
                "epc worktree remove: task app#1.1 of app is unfinished: its HEAD has commits that are not on feat/x"
                f"{FIX}\n",
            )
            kept()
        with self.subTest("a feature holding task worktrees, naming each"):
            self.assertEqual(
                self.refused("feat/x", cwd=ws, action="remove"),
                f"epc worktree remove: feat/x has open tasks in {task.parent}; run "
                "`epc worktree remove app#1.1`\n",
            )
            kept()
        with self.subTest("a call mixing tasks and branches, naming the two forms"):
            said = (
                "epc worktree remove: name feature branches or one task: run `epc worktree remove <branch>...`, or "
                "`epc worktree remove <task>`\n"
            )
            for args in (("app#1.1", "feat/x"), ("feat/x", "app#1.1"), ("app#1.1", "app#1.2")):
                with self.subTest(args=args):
                    self.assertEqual(self.refused(*args, cwd=ws, action="remove"), said)
            kept()
        with self.subTest("a task folder holding uncommitted work"):
            (task / "draft.txt").write_text("draft\n")
            self.assertEqual(
                self.refused("app#1.1", cwd=ws, action="remove"),
                f"epc worktree remove: {task} has uncommitted changes; commit or discard the changes: draft.txt\n",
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
            "epc worktree remove: task app#1.1 of app is unfinished: task/feat/x/app-1.1 has changes that are not on "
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

    def test_a_merge_driver_hides_no_change_of_an_unfinished_task_whose_folder_is_gone(
        self,
    ) -> None:
        lines = "".join(f"{number}\n" for number in range(20))
        ours = lines.replace("3\n", "feature\n", 1)
        theirs = lines.replace("3\n", "task\n", 1)
        # (the task's files, the feature's, what it renames, the attribute in the default branch,
        # config, whether the feature has the task's change)
        changed = {"d/a": theirs}, {"d/a": ours}
        cases = {
            "by an attribute": (*changed, None, "d/a merge=ours", {}, False),
            "with = in its name": (
                *changed,
                None,
                "d/a merge=a=b",
                {"merge.a=b.driver": "true"},
                False,
            ),
            "git's own union": (
                {"d/a": lines.replace("3\n", "", 1)},
                {"d/a": ours},
                None,
                "d/a merge=union",
                {},
                False,
            ),
            "on the name the feature gave the file": (
                {"d/a": theirs},
                {"d/b": ours},
                ("d/a", "d/b"),
                "d/b merge=ours",
                {},
                False,
            ),
            "the feature has the change and more": (
                {"d/a": theirs},
                {"d/a": theirs.replace("15\n", "more\n")},
                None,
                "",
                {},
                True,
            ),
            "by merge.default": (*changed, None, "", {"merge.default": "ours"}, False),
            "in a folder the feature renamed": (
                {"d/new": theirs},
                {"e/new": ours},
                ("d", "e"),
                "e/new merge=ours",
                {"merge.directoryRenames": "true"},
                False,
            ),
            "through a clean filter": (
                {"d/a": lines + "secret\n"},
                {"d/a": ours},
                None,
                "d/a filter=drop",
                {"merge.renormalize": "true", "filter.drop.clean": "sed /secret/d"},
                False,
            ),
            "the feature has the change": (
                {"d/a": theirs},
                {"d/a": theirs},
                None,
                "d/a merge=ours",
                {},
                True,
            ),
            "the feature renamed the file after it": (
                {"d/a": theirs},
                {"d/b": theirs},
                ("d/a", "d/b"),
                "",
                {},
                True,
            ),
        }
        for name, (task_files, own_files, renamed, driven, settings, held) in cases.items():
            with self.subTest(name):
                self.setUp()
                ws, feature = self.feature()
                primary = ws / "main" / "app"
                for key, value in {"merge.ours.driver": "true", **settings}.items():
                    git("config", key, value, cwd=primary)

                def commit(checkout: Path, files: Mapping[str, str]) -> None:
                    for path, text in files.items():
                        (checkout / path).parent.mkdir(exist_ok=True)
                        (checkout / path).write_text(text)
                    git("add", "-A", cwd=checkout)
                    git(*HOOKLESS, "commit", "-qm", "feat: change", cwd=checkout)

                commit(feature, {"d/a": lines})
                self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
                task = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
                commit(task, task_files)
                tip = self.head("HEAD", task)
                if renamed:
                    git("mv", *renamed, cwd=feature)
                commit(feature, own_files)
                commit(primary, {".gitattributes": f"{driven}\n"})
                shutil.rmtree(task.parent)
                # Without git's record of the folder, the task's branch alone tells what is left.
                git("worktree", "prune", cwd=primary)
                if held:
                    self.epc("worktree", "remove", "app#1.1", cwd=ws)
                    self.assertNotIn("task/feat/x/app-1.1", self.branches(ws))
                else:
                    self.assertIn("app#1.1", self.refused("app#1.1", cwd=ws, action="remove"))
                    self.assertEqual(self.head("task/feat/x/app-1.1", primary), tip)

    def test_epc_worktree_remove_reads_a_name_without_hash_or_of_a_branch_as_a_branch(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("worktree", "add", "-q", str(ws / "1.2" / "app"), "-b", "1.2", cwd=primary)
        git("branch", "#0.1", cwd=primary)
        self.assertIn("has no worktree of #0.1", self.refused("#0.1", cwd=ws, action="remove"))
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
        self.assertIn("has no repo web; it has app", said)
        self.assertTrue((task / ".git").is_file())
        self.assertTrue(feature.is_dir())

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
        for branch in ("fix/deep/a", "feat/deep/a"):
            self.take_pushed(ws, branch)
        self.epc("feature", "start", "feat/b", cwd=ws)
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
        self.epc("feature", "start", "feat/y", cwd=ws)
        self.epc("task", "start", "app#2.1", "feat/y", cwd=ws)
        self.assertEqual(
            self.refused("feat/x", cwd=ws, action="remove"),
            f"epc worktree remove: feat/x has open tasks in {task.parent}; run "
            "`epc worktree remove app#1.1`\n",
        )
        self.assertTrue(feature.is_dir())
        self.assertIn("task/feat/x/app-1.1", self.branches(ws))

    def test_epc_worktree_remove_of_a_feature_deleted_by_hand_keeps_the_other_missing_worktrees(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.epc("feature", "start", "feat/y", cwd=ws)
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
        git(*HOOKLESS, "push", "-q", "origin", "HEAD:main", cwd=feature)
        primary = ws / "main" / "app"
        git("remote", "set-url", "origin", str(self.dir / "missing.git"), cwd=primary)
        out = self.epc("worktree", "remove", "feat/x", cwd=ws).stdout
        failed = next(line for line in out.splitlines() if "git fetch" in line)
        self.assertIn(str(self.dir / "missing.git"), failed)
        self.assertIn(str(feature), failed)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_worktree_remove_refuses_a_locked_worktree_before_any_teardown(self) -> None:
        ws, feature = self.feature()
        git("worktree", "lock", "--reason", "on a usb disk", feature, cwd=ws / "main" / "app")
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(f'{feature} is locked (reason: "on a usb disk")', stderr)
        self.assertIn(f"worktree unlock {feature}`", stderr)
        self.assertFalse(self.log.exists())

    def test_epc_worktree_remove_keeps_the_unmerged_branch_of_a_worktree_whose_folder_is_gone(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        shutil.rmtree(feature)
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn("feat/x of app has commits that are not on origin/main", stderr)
        self.assertIn("the branch stays", stderr)
        self.assertEqual(self.branches(ws), ["feat/x", "main"])

    def test_epc_worktree_remove_names_the_unlock_of_a_locked_worktree_whose_folder_is_gone(
        self,
    ) -> None:
        ws, feature = self.feature()
        primary = ws / "main" / "app"
        git("worktree", "lock", "--reason", "on a usb disk", feature, cwd=primary)
        shutil.rmtree(feature)
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn("on a usb disk", stderr)
        self.run_step(stderr, f"git -C {primary} worktree unlock {feature}")
        self.epc("worktree", "remove", "feat/x", cwd=ws)
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_worktree_remove_names_the_detached_head_that_has_the_unmerged_commits(
        self,
    ) -> None:
        ws, feature = self.feature()
        git("switch", "-q", "--detach", cwd=feature)
        self.commit(feature)
        head = f"the detached HEAD {self.head('HEAD', feature)[:12]} of {feature}"
        with self.subTest("the commits on the HEAD alone"):
            stderr = self.refused("feat/x", cwd=ws, action="remove")
            self.assertIn(head, stderr)
            self.assertNotIn("feat/x of app", stderr)
        with self.subTest("others on the branch"):
            other = git(
                "commit-tree", "-p", "feat/x", "-m", "feat: y", "feat/x^{tree}", cwd=feature
            )
            git("update-ref", "refs/heads/feat/x", other, cwd=feature)
            stderr = self.refused("feat/x", cwd=ws, action="remove")
            self.assertIn(f"feat/x of app and {head}", stderr)
        self.assertTrue(feature.is_dir())

    def run_step(self, stderr: str, command: str) -> None:
        self.assertIn(f"`{command}`", stderr)
        run(*shlex.split(command), cwd=self.outside, env=self.env)

    def test_epc_worktree_remove_of_a_task_removes_a_peer_left_without_the_tasks_worktree(
        self,
    ) -> None:
        self.workspace("app", "lib")
        ws, _ = self.feature("feat/x", "--repo", "app")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        folder = ws / ".tasks" / "feat/x" / "app-1.1"
        peer, command = folder / "lib", "epc worktree remove app#1.1"
        self.env["KIT_TEST_TEARDOWN"] = 'case "$PWD" in */lib) exit 3;; esac'
        stderr = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertIn(f"checkout.teardown exited 3 in {peer}", stderr)
        self.assertIn(f"`{shlex.join(command.split())}` again", stderr)
        self.assertEqual({path.name for path in folder.iterdir()}, {"app", "lib"})
        del self.env["KIT_TEST_TEARDOWN"]
        self.epc("worktree", "remove", "app#1.1", cwd=ws)
        self.assertFalse(folder.exists())
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        git("worktree", "remove", folder / "app", cwd=ws / "main" / "app")
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(f"{folder}; run `{command}`", stderr)
        with self.subTest("a peer with uncommitted changes"):
            (peer / "draft.txt").write_text("draft\n")
            stderr = self.refused("app#1.1", cwd=ws, action="remove")
            self.assertIn(f"{peer} has uncommitted changes", stderr)
            self.assertIn("draft.txt", stderr)
            (peer / "draft.txt").unlink()
        with self.subTest("a peer with a commit on no branch"):
            start = self.head("HEAD", peer)
            self.commit(peer)
            stderr = self.refused("app#1.1", cwd=ws, action="remove")
            self.assertIn(f"`git -C {peer} branch <name>`", stderr)
            git("reset", "-q", "--hard", start, cwd=peer)
        self.log.unlink()
        self.epc("worktree", "remove", "app#1.1", cwd=ws)
        self.assertEqual(self.log.read_text().splitlines(), [f"teardown {peer}"])
        self.assertFalse((ws / ".tasks").exists())

    def test_epc_worktree_remove_tells_a_worktree_of_no_task_from_the_open_tasks(self) -> None:
        ws, _, task = self.task()
        primary, stray = ws / "main" / "app", ws / ".tasks" / "feat/x" / "scratch" / "app"
        git("worktree", "add", "-q", "--detach", stray, "main", cwd=primary)
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        self.assertIn(f"{task.parent}; run `epc worktree remove app#1.1`; {stray} is", stderr)

    def test_the_commands_of_a_refusal_quote_a_branch_name_the_shell_reads(self) -> None:
        ws, feature = self.feature("feat/a&b")
        self.epc("task", "start", "app#1.1", "feat/a&b", cwd=ws)
        task = ws / ".tasks" / "feat/a&b" / "app-1.1" / "app"
        for checkout in (feature, task):
            (checkout / "README.md").write_text(f"{checkout}\n")
            git(*HOOKLESS, "commit", "-qam", "feat: change the readme", cwd=checkout)
        git("switch", "-q", "--detach", "feat/a&b", cwd=task)
        stderr = self.refused("app#1.1", cwd=ws, action="remove")
        self.assertIn(f"`git -C {ws / 'main' / 'app'} branch -D 'task/feat/a&b/app-1.1'`", stderr)

    def test_epc_worktree_remove_of_a_feature_names_each_open_task_once_and_removes_nothing(
        self,
    ) -> None:
        self.workspace("app", "lib")
        ws, feature = self.feature("feat/x", "--repo", "app")
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.2", "feat/x", cwd=ws)
        tasks = ws / ".tasks" / "feat/x"
        self.assertTrue(worktree.is_peer(tasks / "app-1.1" / "lib"))
        git("worktree", "unlock", tasks / "app-1.2" / "lib", cwd=ws / "main" / "lib")
        git("worktree", "remove", tasks / "app-1.2" / "lib", cwd=ws / "main" / "lib")
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        for task in ("app#1.1", "app#1.2"):
            with self.subTest(task=task):
                self.assertEqual(stderr.count(f"`epc worktree remove {task}`"), 1)
                self.assertIn(str(tasks / task.replace("#", "-")), stderr)
        self.assertTrue((feature / ".git").exists())
        self.assertTrue((tasks / "app-1.1" / "app" / ".git").exists())
        self.assertTrue((tasks / "app-1.2" / "app" / ".git").exists())

    def test_epc_worktree_remove_names_the_refusal_of_every_repo(self) -> None:
        self.workspace("app", "lib")
        ws, _ = self.feature("feat/x", "--repo", "app", "--repo", "lib")
        for repo in ("app", "lib"):
            (ws / "feat/x" / repo / "draft.txt").write_text("draft\n")
        stderr = self.refused("feat/x", cwd=ws, action="remove")
        for repo in ("app", "lib"):
            with self.subTest(repo=repo):
                self.assertIn(f"{ws / 'feat/x' / repo} has uncommitted changes", stderr)

    def test_epc_worktree_remove_of_several_branches_removes_none_when_one_is_refused(self) -> None:
        ws, feature = self.feature()
        self.commit(feature)
        git(*HOOKLESS, "push", "-q", "origin", "HEAD:main", cwd=feature)
        self.epc("feature", "start", "feat/y", cwd=ws)
        other = ws / "feat/y" / "app"
        (other / "scratch.txt").write_text("uncommitted\n")
        self.log.unlink()
        self.assertEqual(
            self.refused("feat/x", "feat/y", cwd=ws, action="remove"),
            f"epc worktree remove: {other} has uncommitted changes; ask the user to move or discard the changes: scratch.txt\n",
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
            "epc worktree remove: not in a workspace; run `epc setup`\n",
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
            self.epc("feature", "start", feature, "--repo", "app", cwd=self.ws)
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
            self.epc("feature", "start", "feat/y", cwd=self.ws)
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

    def test_a_removal_reports_uncommitted_changes_before_a_submodules_commit(self) -> None:
        self.prepared()
        checkout = self.started()
        self.branch_alone(checkout / "vendor")
        (checkout / "mine.txt").write_text("mine\n")
        result = self.epc("worktree", "remove", "app#1.1", cwd=self.ws, check=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{checkout} has uncommitted changes", result.stderr)
        self.assertNotIn("worktree remove -f -f", result.stderr)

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
            git("commit", "-qm", "feat: move it", cwd=first)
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
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["origin"] = "https://github.com/example/app.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/app")
        host.permission("example/app", "alice", "write")
        body = "## Tasks\n\n- [ ] `#1.1` One: Planned"
        host.issue("example/app", 1, "alice", title="`feat/x`: a feature", body=body)
        self.env = dict(self.env, **host.env())
        checkout = self.started("app-1.1")
        self.branch_alone(checkout / "vendor")
        (checkout / "vendor" / "mine.txt").write_text("mine\n")
        cancel = ("task", "cancel", "app#1.1", "--reason", "dropped")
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
        self.epc("feature", "start", "feat/x", "--repo", "lib", cwd=self.ws)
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
        self.start_unissued("feat/x")
        self.checkout = self.ws / "feat/x" / "repo"
        self.head = self.commit(self.checkout, "feat: x")

    def branches(self) -> list[str]:
        return git(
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
            f"epc worktree remove: feat/x has the commits {later[:12]} after "
            f"{self.head[:12]}, the head of owner/repo#40, which closed unmerged; open a PR for them, or "
            f"run `git -C {primary} worktree remove {self.checkout}`, then "
            f"`git -C {primary} branch -D feat/x`\n",
        )
        self.assertEqual(self.branches(), ["feat/x", "main"])

    def test_epc_worktree_remove_names_the_detached_head_with_commits_past_its_closed_prs_head(
        self,
    ) -> None:
        self.host.pull(
            "owner/repo", 40, "alice", head="feat/x", state="closed", title="feat: x", sha=self.head
        )
        git("switch", "-q", "--detach", cwd=self.checkout)
        later = self.commit(self.checkout, "feat: later", name="later.txt")
        primary = self.ws / "main" / "repo"
        stderr = self.epc("worktree", "remove", "feat/x", ok=False).stderr
        self.assertIn(f"the detached HEAD {later[:12]} of {self.checkout} has", stderr)
        self.assertIn(f"`git -C {primary} branch <name> {later[:12]}`", stderr)
        self.assertNotIn("feat/x has the commits", stderr)
        self.assertEqual(self.branches(), ["feat/x", "main"])

    def test_the_steps_for_a_detached_head_past_its_merged_prs_head_keep_its_commits(self) -> None:
        self.host.pull("owner/repo", 40, "alice", head="feat/x", merged=True, sha=self.head)
        git("switch", "-q", "--detach", cwd=self.checkout)
        later = self.commit(self.checkout, "feat: later", name="later.txt")
        primary = self.ws / "main" / "repo"
        stderr = self.epc("worktree", "remove", "feat/x", ok=False).stderr
        self.assertEqual(stderr.count("detached"), 1)
        steps = re.findall("`([^`]+)`", stderr)
        self.assertEqual(
            steps,
            [
                f"git -C {primary} branch <name> {later[:12]}",
                f"git -C {self.checkout} switch feat/x",
            ],
        )
        for step in steps:
            git(*shlex.split(step.replace("<name>", "feat/later"))[1:], cwd=self.ws)
        self.epc("worktree", "remove", "feat/x")
        self.assertFalse(self.checkout.exists())
        self.assertEqual(self.branches(), ["feat/later", "main"])
        self.assertEqual(git("rev-parse", "feat/later", cwd=primary), later)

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
                    "epc worktree remove: feat/x of repo has commits that are not on origin/main; "
                    "the folder stays until they are merged\n",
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
        git("clone", "-q", "--bare", str(self.origin), str(self.upstream), cwd=self.ws)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["remotes"]["upstream"] = "https://github.com/up/repo.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        git("remote", "add", "upstream", str(self.upstream), cwd=self.primary)
        self.host.repo(REPO, parent="up/repo")
        self.host.fork_remotes(REPO, self.origin, self.upstream)

    def advance(self, remote: Path, name: str) -> str:
        scratch = Path(tempfile.mkdtemp(dir=self.ws)) / "scratch"
        git("clone", "-q", str(remote), str(scratch), cwd=self.ws)
        head = self.commit(scratch, f"feat: add {name}", name=name)
        git("push", "-q", "origin", "main", cwd=scratch)
        return head

    def bare_head(self, remote: Path) -> str:
        return git("rev-parse", "refs/heads/main", cwd=remote)

    def notes(self, run: subprocess.CompletedProcess[str]) -> list[str]:
        return [
            line
            for line in run.stdout.splitlines()
            if "sync the fork" in line or "did not sync" in line
        ]

    def test_epc_sync_fetches_upstream_in_a_repo_listing_it(self) -> None:
        self.host.refuse(self.SYNC, 409)
        tip = self.advance(self.upstream, "up.txt")
        self.epc("sync")
        self.assertEqual(git("rev-parse", "refs/remotes/upstream/main", cwd=self.primary), tip)

    def test_epc_sync_asks_the_host_to_sync_the_forks_default_branch_with_upstreams_then_fast_forwards_the_primary_checkout(
        self,
    ) -> None:
        tip = self.advance(self.upstream, "up.txt")
        run = self.epc("sync")
        self.assertIn((self.SYNC, {"branch": "main"}), self.host.writes)
        self.assertEqual(self.bare_head(self.origin), tip)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.primary), tip)
        self.assertEqual(self.notes(run), [])

    def test_epc_sync_prints_one_note_where_the_host_refuses_the_forks_sync_and_goes_on_with_its_other_steps_its_exit_status_unchanged(
        self,
    ) -> None:
        self.advance(self.upstream, "up.txt")
        fix = "; sync the fork on its page on GitHub"
        cases = (
            ("refused", lambda: self.host.refuse(self.SYNC, 409), {}, "409 "),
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
                [note] = self.notes(run)
                for part in (REPO, answer, fix):
                    self.assertIn(part, note)
                self.assertEqual(run.stderr, "")
                self.assertEqual(git("rev-parse", "HEAD", cwd=self.primary), tip)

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
        self.epc("sync", env={"PATH": f"{folder}{os.pathsep}{ENV['PATH']}"})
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
        self.epc("feature", "start", "feat/x")
        self.folder = self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo"

    def test_epc_worktree_remove_of_an_unfinished_task_sets_its_line_back_to_planned(self) -> None:
        self.host.app(installed=True)
        app = self.host.app_env()
        self.epc("feature", "start", "feat/x", env=app)
        self.epc("task", "start", "repo#18.1", env=app)
        self.assertTrue(self.body(self.ISSUE).endswith(self.STARTED), self.body(self.ISSUE))
        run = self.epc("worktree", "remove", "repo#18.1", env=app)
        self.assertIn(f"{REPO}#18 task repo#18.1: Planned\n", run.stdout)
        self.assertTrue(
            self.body(self.ISSUE).endswith("- [ ] `#18.1` First: Planned"), self.body(self.ISSUE)
        )
        self.assertFalse(self.folder.exists())
        self.epc("task", "start", "repo#18.1", env=app)
        self.assertEqual(git("branch", "--show-current", cwd=self.folder), "task/feat/x/repo-18.1")

    def test_epc_worktree_remove_of_a_task_warns_where_its_line_goes_unwritten_naming_the_fix_and_removes_its_folder(
        self,
    ) -> None:
        self.epc("task", "start", "repo#18.1")
        self.host.refuse(self.ISSUE, 500)
        run = self.epc("worktree", "remove", "repo#18.1")
        self.assertRegex(
            run.stdout,
            rf"(?m)^epc: {REPO}#18: cannot write task repo#18\.1's line: .*; "
            r"run `epc task start repo#18\.1 --take` again$",
        )
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.body(self.ISSUE), self.STARTED)

    def test_epc_worktree_remove_of_a_finished_task_keeps_its_line_checked(self) -> None:
        self.epc("task", "start", "repo#18.1")
        feature = self.ws / "feat/x" / "repo"
        self.commit(feature, "feat: first\n\nTask: #18.1")
        checked = f"## Tasks\n\n- [x] `#18.1` First: {git('rev-parse', 'HEAD', cwd=feature)[:12]}"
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
            "epc: feat/x is owned by other[bot]; leave the branch, or if the user "
            "asks, run `epc feature take feat/x`\n",
            run.stdout,
        )
        self.assertNotIn("cannot write", run.stdout)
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
        self.epc("feature", "start", "feat/y", "--base", "feat/x", cwd=ws)
        self.epc("feature", "start", "feat/z", cwd=ws)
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

    def trouble(self, out: str, folder: Path) -> dict[str, str]:
        """{path: the row's text} of "checkouts in trouble"."""
        lines = out.splitlines()
        start = lines.index("checkouts in trouble") + 1 if "checkouts in trouble" in lines else 0
        rows = itertools.takewhile(
            lambda line: line.startswith(" "), lines[start:] if start else []
        )
        return {
            os.path.normpath(folder / path): text.strip()
            for path, text in (line.strip().split(" ", 1) for line in rows)
        }

    def test_epc_worktree_list_names_each_checkout_in_trouble_with_the_command_that_ends_it(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        primary, lib = ws / "main" / "app", ws / "main" / "lib"

        def fail_setup(folder: str, *command: str) -> None:
            self.env["KIT_TEST_STOP"] = f'case "$PWD" in */{folder}/*) exit 1;; esac'
            self.assertEqual(self.epc(*command, cwd=ws, check=False).returncode, 1)
            del self.env["KIT_TEST_STOP"]

        start = ("feature", "start")
        for branch in ("feat/x", "feat/out", "feat/sync", "feat/merge"):
            self.epc(*start, branch, "--repo", "app", cwd=ws)
        self.epc(*start, "feat/solo", "--repo", "app", "--peers", "none", cwd=ws)
        # First: a later epc sync would finish the other unfinished peers.
        shutil.rmtree(ws / "feat/sync" / "lib")
        git("worktree", "prune", cwd=lib)
        fail_setup("feat/sync", "sync")
        fail_setup("feat/new", *start, "feat/new", "--repo", "app")
        fail_setup("feat/half", *start, "feat/half", "--repo", "app")
        fail_setup("feat/chosen", *start, "feat/chosen", "--repo", "app", "--peers", "lib")
        fail_setup("feat/own", *start, "feat/own", "--repo", "app", "--peers", "none")
        git("worktree", "add", "-q", "--detach", ws / "feat/own" / "lib", cwd=lib)
        fail_setup("app-1.1", "task", "start", "app#1.1", "feat/x")
        self.push_commit("app")
        fail_setup("merge", "feature", "merge", "feat/merge", "--repo", "app")
        (self.admin_of(ws / "feat/half" / "lib") / "index").unlink()
        spare = self.outside / "spare"
        git("worktree", "move", ws / "feat/out" / "app", spare, cwd=primary)
        # No trouble: a run that is alive, and worktrees of the user's own.
        self.epc(*start, "feat/live", "--repo", "app", "--peers", "none", cwd=ws)
        live = layout.unfinished_reason(False, os.getpid(), lock.started(os.getpid()))
        git("worktree", "lock", "--reason", live, ws / "feat/live" / "app", cwd=primary)
        git("worktree", "add", "-q", "-b", "mine", self.outside / "mine", cwd=primary)
        git("worktree", "add", "-q", "--detach", self.outside / "loose", cwd=primary)
        git("worktree", "add", "-q", "--detach", ws / "feat/solo" / "lib", cwd=lib)

        before = snapshot(self.outside)
        out = self.list()
        self.assertEqual(snapshot(self.outside), before)
        # A listed repo without a primary checkout changes none of the rows.
        settings = (ws / "epicycle.json").read_text()
        listed = json.loads(settings)
        gone = {"remotes": {"origin": str(self.outside / "gone.git")}}
        listed["repos"] = {"gone": gone, **listed["repos"]}
        (ws / "epicycle.json").write_text(json.dumps(listed))
        self.assertEqual(self.list(), out)
        (ws / "epicycle.json").write_text(settings)
        task = ws / ".tasks" / "feat/x" / "app-1.1"
        merge = ws / ".tasks" / "feat/merge" / "merge"
        expected = {
            ws / "feat/new" / "app": "epc feature start feat/new --repo app",
            ws / "feat/new" / "lib": "epc sync",
            ws / "feat/sync" / "lib": "epc sync",
            ws / "feat/half" / "app": "epc feature start feat/half --repo app",
            ws / "feat/half" / "lib": f"git -C {lib} worktree remove -f -f {ws}/feat/half/lib",
            ws / "feat/chosen" / "app": "epc feature start feat/chosen --repo app",
            ws / "feat/chosen" / "lib": "epc feature start feat/chosen --repo app",
            ws / "feat/own" / "app": "epc feature start feat/own --repo app",
            task / "app": "epc task start app#1.1 feat/x",
            task / "lib": "epc sync",
            merge / "app": "epc feature merge --abort feat/merge",
            merge / "lib": "epc sync",
            spare: f"git -C {primary} worktree move {spare} {ws}/feat/out/app",
        }
        rows = self.trouble(out, ws)
        self.assertEqual(set(rows), {str(path) for path in expected})
        for path, command in expected.items():
            with self.subTest(path=path.relative_to(self.outside)):
                self.assertIn(f"`{command}`", rows[str(path)])
        self.assertEqual(self.row(out, "feat/x/app"), "no task finished, 0 ahead of main")
        self.assertEqual(self.row(out, "feat/solo/lib"), "detached")
        self.assertEqual(self.row(out, "feat/own/lib"), "detached")
        self.assertIn("ask the user to run", rows[str(ws / "feat/half" / "lib")])
        self.assertIn("deletes the files there", rows[str(merge / "app")])

        # Each command, as printed, ends the trouble.
        # The removal goes first: the start beside it refuses until it has run.
        for path, text in sorted(rows.items(), key=lambda row: "remove -f" not in row[1]):
            with self.subTest(run=path):
                if path not in self.trouble(self.list(), ws):
                    continue
                for command in re.findall("`([^`]+)`", text):
                    words = shlex.split(command)
                    if words[0] == "epc":
                        self.epc(*words[1:], cwd=ws)
                    else:
                        run(*words, cwd=ws)
        self.assertEqual(self.trouble(self.list(), ws), {})

    def test_the_command_of_an_unfinished_peer_beside_a_merge_keeps_a_resolved_conflict(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        feature = ws / "feat/m" / "app"
        self.epc("feature", "start", "feat/m", "--repo", "app", cwd=ws)
        self.commit(feature, "README.md")
        self.push_commit("app", path="README.md")
        self.epc("feature", "merge", "feat/m", "--repo", "app", cwd=ws, check=False)
        merge = ws / ".tasks" / "feat/m" / "merge"
        (merge / "app" / "README.md").write_text("resolved\n")
        git("add", "README.md", cwd=merge / "app")
        shutil.rmtree(merge / "lib")
        git("worktree", "prune", cwd=ws / "main" / "lib")
        self.env["KIT_TEST_STOP"] = 'case "$PWD" in */merge/lib) exit 1;; esac'
        self.assertEqual(self.epc("sync", cwd=ws, check=False).returncode, 1)
        del self.env["KIT_TEST_STOP"]

        # A run killed inside git merge leaves the mark of an unfinished worktree.
        ended = subprocess.Popen(["true"])
        ended.wait()
        mark = layout.unfinished_reason(False, ended.pid, "ended")
        git("worktree", "lock", "--reason", mark, merge / "app", cwd=ws / "main" / "app")

        rows = self.trouble(self.list(), ws)
        self.assertEqual(list(rows), [str(merge / "lib")])
        self.assertIn("`epc sync`", rows[str(merge / "lib")])
        self.epc("sync", cwd=ws)
        self.assertEqual(self.trouble(self.list(), ws), {})
        self.assertEqual((merge / "app" / "README.md").read_text(), "resolved\n")
        self.assertTrue((self.admin_of(merge / "app") / "MERGE_HEAD").exists())
        git("commit", "-q", "--no-edit", cwd=merge / "app")
        self.assertEqual(self.trouble(self.list(), ws), {})

    def test_the_command_of_an_unfinished_chosen_peer_names_the_repo_whose_start_stopped(
        self,
    ) -> None:
        ws = self.workspace("app", "lib", "web")
        self.epc("feature", "start", "feat/p", "--repo", "app", "--peers", "web", cwd=ws)
        git("worktree", "remove", "-f", "-f", ws / "feat/p" / "web", cwd=ws / "main" / "web")
        self.env["KIT_TEST_STOP"] = 'case "$PWD" in */feat/p/web) exit 1;; esac'
        start = ("feature", "start", "feat/p", "--repo", "lib")
        self.assertEqual(self.epc(*start, cwd=ws, check=False).returncode, 1)
        del self.env["KIT_TEST_STOP"]
        rows = self.trouble(self.list(), ws)
        self.assertEqual(set(rows), {str(ws / "feat/p" / repo) for repo in ("lib", "web")})
        self.assertIn(f"`{shlex.join(['epc', *start])}`", rows[str(ws / "feat/p" / "web")])
        self.epc(*start, cwd=ws)
        self.assertEqual(self.trouble(self.list(), ws), {})

    def test_epc_worktree_list_shows_worktrees_whose_folder_is_gone(self) -> None:
        ws, feature = self.feature()
        outside = self.outside / "elsewhere"
        git("worktree", "add", "-q", "--detach", outside, cwd=ws / "main" / "app")
        shutil.rmtree(feature.parent)
        shutil.rmtree(outside)
        out = self.list(cwd=ws)
        self.assertIn("checkouts in trouble", out.splitlines())
        for path in ("feat/x/app", str(outside.resolve())):
            self.assertIn("`epc doctor`", self.row(out, path))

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
            self.epc("feature", "start", branch, cwd=ws)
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
            self.epc("feature", "start", branch, cwd=ws)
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

    def test_epc_worktree_list_counts_a_feature_against_upstream_and_shows_its_open_pr_there(
        self,
    ) -> None:
        host, env = self.hosted("feat/y")
        ws, fork = self.ws, "example/app"
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = "https://github.com/up/app.git"
        (ws / "epicycle.json").write_text(json.dumps(data))
        host.repo("up/app")
        host.feature(fork, 1, "feat/x")
        host.feature(fork, 2, "feat/y")
        host.pull("up/app", 7, "alice", head="send/feat/x", head_repo=fork, draft=True)
        host.pull("up/app", 8, "bob", head="send/feat/y", head_repo="bob/app")
        primary = ws / "main" / "app"
        git("remote", "add", "-f", "-m", "main", "upstream", str(primary), cwd=primary)
        bare = "no task finished, 0 ahead of upstream/main"
        out = self.list(env=env)
        self.assertEqual(self.row(out, "feat/x/app"), f"{bare}, PR up/app#7 draft into main")
        self.assertEqual(self.row(out, "feat/y/app"), bare)
        host.deny("/repos/up/app/pulls", 403)
        self.assertEqual(self.row(self.list(env=env), "feat/x/app"), bare)

    def test_epc_worktree_list_looks_up_the_prs_of_all_features_with_one_token(self) -> None:
        host, env = self.hosted("feat/y", "feat/z", "feat/w")
        host.app(installed=["example/app"])
        prs = dict(enumerate(("feat/x", "feat/y", "feat/z", "feat/w"), 7))
        for number, branch in prs.items():
            host.pull("example/app", number, "alice", head=branch)
        cache = self.dir / "cache" / "agent"
        # The command opens two sessions: for the other orchestrators' issues, and for the PRs.
        for written, count in ((True, 1), (False, 2)):
            with self.subTest(written=written):
                if not written:
                    shutil.rmtree(cache)
                    cache.write_text("a file where the cache folder goes\n")
                host.minted.clear()
                host.requests.clear()
                out = self.list(env={**env, **host.app_env()})
                for number, branch in prs.items():
                    self.assertIn(f"PR #{number} ready", self.row(out, f"{branch}/app"))
                self.assertEqual(len(host.minted), count)
                self.assertEqual(host.requests.count("/repos/example/app/installation"), count)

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
        self.epc("feature", "start", "feat/x", "--repo", "app,docs", cwd=ws)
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
        row = self.row(out, "feat/y")
        self.assertIn("feat/y/app has feat/other", row)
        self.assertIn(f"`git -C {ws / 'feat/y' / 'app'} switch feat/y`", row)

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
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        git(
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

    def test_each_command_names_epc_sync_for_a_worktree_that_lost_its_git_file(self) -> None:
        ws, feature = self.feature()
        (feature / "notes.txt").write_text("mine\n")
        before = dict(contents(feature))
        (feature / ".git").unlink()
        self.assertIn("`epc doctor`", self.trouble(self.list(), ws)[str(feature)])
        for command in (
            ("doctor",),
            ("worktree", "remove", "feat/x"),
            ("feature", "start", "feat/x", "--repo", "app"),
        ):
            with self.subTest(command=command):
                result = self.epc(*command, cwd=ws, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                line = f"{feature} has no .git file; run `epc sync`"
                self.assertIn(line, result.stdout + result.stderr)
        said = self.refused("feat/x/app", cwd=ws, action="remove")
        self.assertIn("run `epc worktree remove feat/x`", said)
        self.epc("sync", cwd=ws)
        self.assertNotIn("checkouts in trouble", self.list())
        self.assertEqual(dict(contents(feature)), before)
        shutil.rmtree(feature)
        said = self.refused("feat/x/app", cwd=ws, action="remove")
        self.assertIn("run `epc worktree remove feat/x`", said)

    def test_each_command_names_a_step_that_ends_what_is_wrong_at_a_worktrees_path(self) -> None:
        def no_record(feature: Path) -> None:
            (feature / ".git").write_text("gitdir: /nowhere\n")

        def clone(feature: Path) -> None:
            primary = feature.parents[2] / "main" / "app"
            feature.rename(self.dir / "kept")
            git("clone", "-q", primary, feature, cwd=self.dir)

        def broken_link(feature: Path) -> None:
            feature.rename(self.dir / "kept")
            feature.symlink_to(self.dir / "nowhere")

        for spoil, step in ((no_record, "epc sync"), (clone, "move it"), (broken_link, "move it")):
            with self.subTest(spoil.__name__):
                self.setUp()
                ws, feature = self.feature()
                spoil(feature)
                for command in (("doctor",), ("worktree", "remove", "feat/x")):
                    result = self.epc(*command, cwd=ws, check=False)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(step, result.stdout + result.stderr)
                if step == "epc sync":
                    self.epc("sync", cwd=ws)
                else:
                    feature.rename(self.dir / "moved")
                self.epc("worktree", "remove", "feat/x", cwd=ws)
                self.assertEqual(self.branches(ws), ["main"])

    def test_epc_worktree_list_counts_a_feature_against_the_default_branch_once_its_base_is_gone(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.epc("feature", "start", "feat/y", "--base", "feat/x", cwd=ws)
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
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        git("worktree", "remove", ws / "feat/x" / "app", cwd=primary)
        out = self.list()
        self.assertIn("\nfeat/x\n  .tasks/feat/x/app-1.1/app", out)
        self.assertEqual(
            self.row(out, ".tasks/feat/x/app-1.1/app"), "task/feat/x/app-1.1, 0 ahead of feat/x"
        )

        self.epc("feature", "start", "feat/y", cwd=ws)
        self.epc("task", "start", "app#1.2", "feat/y", cwd=ws)
        shutil.rmtree(ws / "feat/y")
        out = self.list()
        self.assertIn("\nfeat/y\n  .tasks/feat/y/app-1.2/app", out)

        git(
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
            "has feat/zzz checked out, a branch of another task folder",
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
            "has feat/zzz checked out in place of task/feat/x/app-1.1",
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
        self.epc("feature", "start", "feat/a-b", cwd=ws)
        self.take_pushed(ws, "feat/a/b")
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
        self.assertIn("feat/x/app has feat/renamed", reason)
        self.assertIn("epc convert --dry-run", reason)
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
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        git("worktree", "remove", ws / "feat/x" / "app", cwd=primary)
        git("switch", "-q", "feat/x", cwd=ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        out = self.list()
        self.assertNotIn("feat/x", out.splitlines())
        self.assertEqual(
            self.row(out, ".tasks/feat/x/app-1.1/app"),
            "has feat/x checked out in place of task/feat/x/app-1.1",
        )


class AgentCommitTest(HostCase):
    BOT = "agents[bot] <4100+agents[bot]@users.noreply.github.com>"
    USER = "test <test@example.invalid>"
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
        git("remote", "set-url", "origin", self.SSH, cwd=self.primary)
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
        user.write_text(Path(ENV["GIT_CONFIG_GLOBAL"]).read_text() + text)
        return user

    def finish(
        self, ok: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.epc(
            "task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first", ok=ok, env=env
        )

    def idents(self, rev: str) -> list[str]:
        return git("log", "-1", "--format=%an <%ae>%n%cn <%ce>", rev, cwd=self.primary).splitlines()

    def pushed(self) -> str | None:
        """Returns None where the bare remote lacks the branch."""
        run = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "refs/heads/feat/x"],
            cwd=self.remote,
            capture_output=True,
            text=True,
            env=ENV,
        )
        return run.stdout.strip() or None

    def git_log(self) -> tuple[str, Path]:
        """Returns (its PATH, the file of its arguments and its variables with an app's token)."""
        folder, log = Path(tempfile.mkdtemp(dir=self.ws)), self.ws / "git-arguments.log"
        (folder / "git").write_text(
            f'#!/bin/sh\n{{ for arg in "$@"; do printf \'%s\\n\' "$arg"; done; env | grep ghs_; }} >>"{log}"\n'
            f'exec {shutil.which("git")} "$@"\n'
        )
        (folder / "git").chmod(0o755)
        return f"{folder}{os.pathsep}{ENV['PATH']}", log

    def moved_main(self, name: str = "more.txt") -> tuple[str, str]:
        """Returns (feat/x's head, main's head)."""
        self.epc("feature", "start", "feat/x")
        head = self.commit(self.ws / "feat/x" / "repo", "feat: feature work", name="feature.txt")
        source = self.ws / ".remotes" / "repo-source"
        (source / name).write_text("main\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "feat: more", cwd=source)
        git("push", "-q", str(self.remote), "main", cwd=source)
        return head, git("rev-parse", "HEAD", cwd=source)

    def test_epc_task_finish_of_an_agent_pushes_as_the_bot_and_keeps_its_token_to_the_push(
        self,
    ) -> None:
        self.app()
        self.task()
        path, log = self.git_log()
        run = self.finish(env={"PATH": path})
        head = git("rev-parse", "feat/x", cwd=self.primary)
        with self.subTest("the bot authors the commit and the user commits it"):
            self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        with self.subTest("a github.com origin is pushed through its https URL"):
            self.assertEqual(self.pushed(), head)
            self.assertIn(
                "/git/owner/repo.git/git-receive-pack",
                [path for method, path, _ in self.host.git_requests if method == "POST"],
            )
            self.assertEqual(git("rev-parse", "refs/remotes/origin/feat/x", cwd=self.primary), head)
            self.assertEqual(
                git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=self.primary),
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
                git("config", "--get-all", "remote.origin.url", cwd=self.primary), self.SSH
            )
            self.assertEqual(
                subprocess.run(
                    ["git", "config", "--get-all", "remote.origin.pushurl"],
                    cwd=self.primary,
                    env=ENV,
                ).returncode,
                1,
            )

    def test_epc_feature_merge_commits_with_the_agents_bot_as_author_and_the_user_as_committer(
        self,
    ) -> None:
        self.app()
        head, main = self.moved_main()
        self.epc("feature", "merge", "feat/x")
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "feat/x", cwd=self.primary).split()[1:],
            [head, main],
        )
        self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_feature_merge_continue_pushes_an_agents_merge_with_bot_as_author_and_user_as_committer(
        self,
    ) -> None:
        self.app()
        head, main = self.moved_main(name="feature.txt")
        self.assertIn(
            "conflicts in feature.txt", self.epc("feature", "merge", "feat/x", ok=False).stderr
        )
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        (checkout / "feature.txt").write_text("both\n")
        git("add", "-A", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        self.epc("feature", "merge", "--continue", "feat/x")
        self.assertEqual(
            git("rev-list", "--parents", "-n", "1", "feat/x", cwd=self.primary).split()[1:],
            [head, main],
        )
        self.assertEqual(
            git("log", "-1", "--format=%s", "feat/x", cwd=self.primary),
            "Merge branch 'main' into feat/x",
        )
        self.assertEqual(self.idents("feat/x"), [self.BOT, self.USER])
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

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
        self.assertIn("pre-receive", self.epc("feature", "merge", "feat/x", ok=False).stderr)
        self.assertEqual(self.host.requests[-1], pulls)

    def checked(self, step: str) -> Path:
        name = agent.cache_file(agent.App(1, Path()), [REPO]).name
        cache = agent_cache({**ENV, **self.host.env()}) / name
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
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_task_finish_pushes_with_a_token_read_after_its_check(self) -> None:
        self.app()
        self.task()
        held = self.checked("mv {cache} {held}\n")
        self.finish()
        self.pushed_after(held)

    def test_epc_task_finish_whose_cached_token_expires_during_its_check_pushes_with_a_renewed_token(
        self,
    ) -> None:
        self.app(expires=agent.RENEW + 2)
        self.task()
        held = self.checked("sleep 3\ncp {cache} {held}\n")
        self.finish()
        self.pushed_after(held)

    def test_epc_task_finish_whose_app_token_goes_unread_at_its_push_names_fixing_it_and_finishing_again(
        self,
    ) -> None:
        self.app()
        self.task()
        head = git("rev-parse", "feat/x", cwd=self.primary)
        config = Path(self.host.env()["XDG_CONFIG_HOME"]) / "epicycle" / "agent.json"
        self.checked(f"mv {{cache}} {{held}}\nrm {shlex.quote(str(config))}\n")
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("cannot read the token of the agents' login for the push: ", run.stderr)
        self.assertTrue(
            run.stderr.endswith(
                "; feat/x and the task stay as they were: run "
                "`epc task finish repo#18.1 feat/x -m <message>` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())

    def test_epc_feature_merge_whose_app_token_goes_unread_at_its_push_names_fixing_it_and_continuing(
        self,
    ) -> None:
        self.app()
        head, _ = self.moved_main()
        config = Path(self.host.env()["XDG_CONFIG_HOME"]) / "epicycle" / "agent.json"
        setup = self.script("setup", f"rm {shlex.quote(str(config))}\n")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["checkout"] = {"setup": shlex.quote(str(setup))}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        run = self.epc("feature", "merge", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(unannounced(run.stderr)), 1, run.stderr)
        self.assertIn("cannot read the token of the agents' login for the push: ", run.stderr)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        self.assertTrue(
            run.stderr.endswith(
                f"; feat/x and the merge in {checkout} stay as they were: "
                "run `epc feature merge --continue feat/x` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())
        self.assertTrue(checkout.is_dir())

    def test_epc_task_finish_whose_config_breaks_mid_check_names_the_fix(self) -> None:
        self.app()
        self.task()
        head = git("rev-parse", "feat/x", cwd=self.primary)
        self.checked(f"printf '{{{{nope' >{shlex.quote(str(self.ws / 'epicycle.json'))}\n")
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("epicycle.json is not valid JSON", run.stderr)
        self.assertIn(
            "run `epc task finish repo#18.1 feat/x -m <message>` again\n",
            run.stderr,
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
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
                "; feat/x and the task stay as they were: run "
                "`epc task finish repo#18.1 feat/x -m <message>` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1")
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertFalse((self.ws / ".scratch" / "ssh.log").exists())
        return run

    def test_epcs_push_refuses_each_users_rule_rewriting_the_full_entry_url(self) -> None:
        self.app()
        checkout = self.task()
        head = git("rev-parse", "feat/x", cwd=self.primary)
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
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))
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

    def test_epcs_push_carries_the_apps_token_past_a_users_credential_settings(
        self,
    ) -> None:
        settings = 'username = another\n\tuseHttpPath = true\n\thelper = "!echo password=other;"\n'
        self.pushed_past(
            "[credential]\n\tusername = other\n\tuseHttpPath = true\n"
            f'[credential "{self.pushes_to}"]\n\t{settings}'
        )

    def scratch_folder(self) -> Path:
        """A new TMPDIR whose path holds a space."""
        folder = self.ws / ".scratch" / "temporary files"
        folder.mkdir(parents=True)
        return folder

    def test_epcs_push_removes_its_tokens_file_whether_origin_refused_or_took_it(self) -> None:
        self.app()
        self.task()
        scratch = self.scratch_folder()
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("pre-receive", self.finish(ok=False, env={"TMPDIR": str(scratch)}).stderr)
        self.assertEqual(list(scratch.rglob("epicycle-push.*")), [])
        hook.unlink()
        self.finish(env={"TMPDIR": str(scratch)})
        self.assertEqual(list(scratch.rglob("epicycle-push.*")), [])
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

    def stop_during_push(self, find: str) -> None:
        """A finish whose push sends SIGTERM to the process that the shell lines of find
        leave in pid, ignores it, and looks for the token's folder while it runs on."""
        self.app()
        self.task()
        scratch, held = self.scratch_folder(), self.ws / ".scratch" / "held.log"
        folder = self.script(
            "git",
            f'case " $* " in *" push "*)\ntrap "" TERM\nls "$TMPDIR" >"{held}"\n{find}\n[ $pid -gt 1 ] && kill -TERM $pid\n'
            'for _ in 1 2 3 4 5 6 7 8 9 10; do\nsleep 0.3\nls "$TMPDIR" | grep -q epicycle-push || break\n'
            f'done\nls "$TMPDIR" >"{held}.after"\nexit 1\n;;\nesac\nexec {shutil.which("git")} "$@"\n',
        ).parent
        path = f"{folder}{os.pathsep}{ENV['PATH']}"
        run = self.finish(ok=False, env={"PATH": path, "TMPDIR": str(scratch)})
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("epicycle-push.", held.read_text())
        self.assertNotIn("epicycle-push.", Path(f"{held}.after").read_text())

    def test_stopping_the_steps_alone_during_a_push_removes_the_tokens_file_while_it_runs(
        self,
    ) -> None:
        # The push's parent is the process of its limit, and that one's the process of the steps.
        self.stop_during_push("pid=$(ps -o ppid= -p $PPID)")

    def test_a_finish_stopped_during_its_push_removes_the_tokens_file_while_the_push_still_runs(
        self,
    ) -> None:
        # epc task finish is the ancestor that is a child of this test's process.
        self.stop_during_push(
            f"pid=$PPID\nwhile [ $pid -gt 1 ] && [ $(ps -o ppid= -p $pid) != {os.getpid()} ]; do\n"
            "pid=$(ps -o ppid= -p $pid)\ndone"
        )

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
        self.finish(env={"PATH": f"{folder}{os.pathsep}{ENV['PATH']}"})
        self.assertIn(f"password={self.host.minted[-1]}", logs[0].read_text().splitlines())
        self.assertNotIn("password=", logs[1].read_text())
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

    def test_epcs_push_of_a_checkout_whose_origin_is_an_ssh_host_alias_carries_the_apps_token_to_the_workspace_entrys_github_url(
        self,
    ) -> None:
        alias = "github-agents:owner/repo.git"
        git("remote", "set-url", "origin", alias, cwd=self.primary)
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
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))
        self.assertEqual(git("config", "--get-all", "remote.origin.url", cwd=self.primary), alias)

    def test_a_finish_in_a_repo_the_installation_leaves_out_keeps_the_task_naming_install_page_and_rerun(
        self,
    ) -> None:
        checkout = self.task()
        self.app(installed=())
        self.host.writes.clear()
        head = git("rev-parse", "feat/x", cwd=self.primary)
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(
            "install the app at https://github.com/apps/agents/installations/new", run.stderr
        )
        self.assertIn("then run `epc task finish repo#18.1 feat/x -m <message>` again", run.stderr)
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1")
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.git_requests, [])

    def test_a_finish_whose_bot_cannot_be_read_refuses_before_building_its_commit(self) -> None:
        self.task()
        self.app()
        self.host.deny("/users/agents%5Bbot%5D", 503, "unavailable")
        head = git("rev-parse", "feat/x", cwd=self.primary)
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        [line] = run.stderr.splitlines()
        for part in (
            "agents[bot]: 503 ",
            "unavailable; run `epc task finish repo#18.1 feat/x -m <message>` again",
        ):
            self.assertIn(part, line)
        self.assertNotIn("git commit", run.stdout)
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        checkout = self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo"
        self.assertEqual(
            git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout), "task/feat/x/repo-18.1"
        )

    def test_a_finish_whose_app_the_host_lacks_refuses_in_the_line_naming_the_app_and_epc_agent_setup(
        self,
    ) -> None:
        self.task()
        self.app()
        for path in ("/app", "/repos/owner/repo/installation"):
            self.host.deny(path, 404, "Integration not found")
        head = git("rev-parse", "feat/x", cwd=self.primary)
        self.host.writes.clear()
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertRegex(
            run.stderr,
            r"^epc task finish: cannot read owner/repo#18: GitHub has no app 1, the agents' app "
            r"in .*agent\.json; .*`epc agent setup`, "
            r"then run `epc task finish repo#18\.1 feat/x -m <message>` again$",
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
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
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

    def test_a_merge_whose_mint_fails_refuses_before_its_merge_naming_its_rerun(self) -> None:
        self.app(expires=60)
        self.task()
        self.finish()
        source = self.ws / ".remotes" / "repo-source"
        (source / "more.txt").write_text("main\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "feat: more", cwd=source)
        git("push", "-q", str(self.remote), "main", cwd=source)
        del self.host.server.posts["/app/installations/100/access_tokens"]
        head = git("rev-parse", "feat/x", cwd=self.primary)
        run = self.epc("feature", "merge", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("cannot get a token for owner/repo", run.stderr)
        self.assertIn("run `epc feature merge feat/x --repo repo` again", run.stderr)
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_a_merge_whose_push_fails_keeps_its_task_worktree_and_epc_feature_merge_continue_pushes_it(
        self,
    ) -> None:
        self.app()
        head, _ = self.moved_main()
        self.tunnels = ["github.com:443"]
        run = self.epc(
            "feature",
            "merge",
            "feat/x",
            ok=False,
            env={"EPICYCLE_GITHUB_GIT": "https://github.com"},
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn(
            " stay as they were: once origin takes the push, run `epc feature merge --continue feat/x` again",
            run.stderr,
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertIsNone(self.pushed())
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "merge" / "repo").is_dir())
        self.epc("feature", "merge", "--continue", "feat/x")
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))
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
        self.epc("feature", "merge", "feat/x", ok=False)
        checkout = self.ws / ".tasks" / "feat/x" / "merge" / "repo"
        if merge:
            git("merge", "--abort", cwd=checkout)
            subprocess.run(["git", *merge], cwd=checkout, capture_output=True, env=ENV)
        (checkout / "feature.txt").write_text("both\n")
        git("add", "-A", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)
        return checkout

    def tagged_merge(self, gpg: Path) -> tuple[Path, str]:
        """Returns (the task worktree, main's head)."""
        signed = ["-c", f"gpg.program={gpg}", "-c", "user.signingKey=k"]
        _, main = self.moved_main(name="feature.txt")
        git("fetch", "-q", str(self.remote), "main", cwd=self.primary)
        git(*signed, "tag", "-s", "v1", "-m", "v1", main, cwd=self.primary)
        checkout = self.stopped_merge(*signed, "merge", "-q", "--no-ff", "v1")
        self.assertIn(
            f"\nmergetag object {main}\n", git("cat-file", "commit", "HEAD", cwd=checkout)
        )
        return checkout, main

    def test_epc_feature_merge_refuses_a_merge_holding_a_mergetag_in_one_line(self) -> None:
        self.app()
        checkout, main = self.tagged_merge(self.gpg()[0])
        head = git("rev-parse", "HEAD", cwd=checkout)
        run = self.epc("feature", "merge", "--continue", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        for part in (
            "`epc feature merge --abort feat/x`",
            "`epc feature merge feat/x main`",
        ):
            self.assertIn(part, run.stderr)
        self.assertEqual(git("rev-parse", "HEAD", cwd=checkout), head)
        self.assertIsNone(self.pushed())

    def test_epc_feature_merge_continue_keeps_the_encoding_header_of_the_merge_it_signs(
        self,
    ) -> None:
        self.app()
        gpg, log = self.gpg()
        self.moved_main(name="feature.txt")
        checkout = self.stopped_merge()
        git(
            "-c",
            "i18n.commitEncoding=ISO-8859-1",
            "commit",
            "-q",
            "--amend",
            "--no-edit",
            cwd=checkout,
        )
        self.assertIn("\nencoding ISO-8859-1\n", git("cat-file", "commit", "HEAD", cwd=checkout))
        self.signing(gpg)
        self.epc("feature", "merge", "--continue", "feat/x")
        made = git("cat-file", "commit", "feat/x", cwd=self.primary)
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
            body="- Owner: `other[bot]`\n\n## Tasks\n\n- [ ] `#18.1` First: In progress"
        )
        head = git("rev-parse", "feat/x", cwd=self.primary)
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                "epc task finish: feat/x is owned by other[bot]; leave the branch, or if the user "
                "asks, run `epc feature take feat/x`"
            ],
        )
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1")
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "")

    def test_epc_task_finish_rerun_with_the_app_refuses_where_another_bot_owns_the_feature_pushing_nothing(
        self,
    ) -> None:
        self.task()
        self.finish(ok=False, env={"EPICYCLE_AGENT": "1"})
        head = git("rev-parse", "feat/x", cwd=self.primary)
        self.app()
        self.feature_issue(
            body="- Owner: `other[bot]`\n\n## Tasks\n\n- [ ] `#18.1` First: In progress"
        )
        run = self.epc("task", "finish", "repo#18.1", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                "epc task finish: feat/x is owned by other[bot]; leave the branch, or if the user "
                "asks, run `epc feature take feat/x`"
            ],
        )
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.primary), head)

    def test_epc_task_finish_of_a_feature_another_bot_takes_mid_write_fails_with_the_refusal(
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
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(
            "epc task finish: feat/x is owned by other[bot]; leave the branch, or if the user "
            "asks, run `epc feature take feat/x`\n",
            run.stderr,
        )
        self.assertNotIn("cannot write", run.stderr)
        self.assertEqual(self.body(), taken)
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))

    def test_epc_task_finish_with_an_app_pushes_nothing_where_the_owner_line_goes_unread(
        self,
    ) -> None:
        self.app()
        self.task()
        self.host.deny(f"/repos/{REPO}/issues", 503, "unavailable")
        run = self.finish(ok=False)
        self.assertIn("cannot read the Owner line of feat/x: ", run.stderr)
        self.assertIn("`epc task finish repo#18.1 feat/x -m <message>` again", run.stderr)
        self.assertIsNone(self.pushed())

    def test_epc_task_finish_with_an_app_finishes_where_the_owner_line_names_the_workspace_in_another_case(
        self,
    ) -> None:
        self.app()
        self.feature_issue(
            body=f"- Owner: `Agents[bot]/{ID.upper()}`\n\n## Tasks\n\n- [ ] `#18.1` First: Planned"
        )
        self.task()
        self.finish()
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_task_finish_without_an_app_commits_as_the_user_and_pushes_as_configured(
        self,
    ) -> None:
        self.task()
        self.finish()
        self.assertEqual(self.idents("feat/x"), [self.USER, self.USER])
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))
        self.assertEqual(self.host.git_requests, [])

    def account(self) -> dict[str, str]:
        """The environment of a workspace whose agents write as octo-agent;
        gh holds its login beside the user's active one."""
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["agent"] = {"account": "octo-agent"}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.host.account()
        self.host.stored = "gho_stored"
        self.host.permission(REPO, "octo-agent", "write")
        orchestrator(self.ws)
        folder = Path(tempfile.mkdtemp(prefix="epicycle-"))
        self.addCleanup(shutil.rmtree, folder)
        return {"PATH": self.host.cli(folder), "EPICYCLE_AGENT": "1"}

    def test_epc_task_finish_as_an_account_pushes_with_its_token_the_commit_it_authors(
        self,
    ) -> None:
        self.git_env.update(self.account())
        self.task()
        run = self.finish()
        self.assertEqual(
            self.idents("feat/x"),
            ["octo-agent <4200+octo-agent@users.noreply.github.com>", self.USER],
        )
        self.assertEqual(self.pushed(), git("rev-parse", "feat/x", cwd=self.primary))
        given = base64.b64encode(b"x-access-token:gho_account").decode()
        pushes = [auth for method, _, auth in self.host.git_requests if method == "POST"]
        self.assertEqual(pushes, [f"Basic {given}"])
        self.assertNotIn("gho_account", run.stdout + run.stderr)
        self.assertIn(f"- Owner: `octo-agent/{ID}`", self.body())

    def test_epc_task_finish_without_a_login_of_the_account_names_it_and_pushes_nothing(
        self,
    ) -> None:
        env = self.account()
        self.git_env.update(env)
        self.task()
        self.host.gh_users.clear()
        self.host.git_requests.clear()
        held = len([path for path, _ in self.host.writes if path != "/stub/gh"])
        run = self.finish(ok=False)
        self.assertEqual(run.returncode, 1)
        [line] = run.stderr.splitlines()
        for value in ("octo-agent", "`gh auth login`", "`epc task finish repo#18.1 feat/x"):
            self.assertIn(value, line)
        self.assertIsNone(self.pushed())
        self.assertEqual(self.host.git_requests, [])
        self.assertEqual(len([path for path, _ in self.host.writes if path != "/stub/gh"]), held)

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
            git("log", "-1", "--format=%B", "feat/x", cwd=self.primary).strip(),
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
                feature.check_feature_name(branch)

    def test_the_take_command_of_a_several_repo_workspace_names_the_repo(self) -> None:
        ws = layout.Workspace("ws", {"app": {}, "lib": {}})
        self.assertEqual(
            tracking.add_command(
                ws, "app", "feat/x", take=True, base=tracking.BRANCH, titled=tracking.UNTITLED
            ),
            "epc feature take feat/x --repo app --base <branch> --title <title>",
        )

    def test_an_issues_url_names_its_repo_and_number(self) -> None:
        host, repo, number = provider.parse_name("https://github.com/example/lib/issues/12")
        self.assertIsNotNone(host)
        self.assertEqual((repo, number), ("example/lib", 12))


class TaskNameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(dir=tmp()))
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
        task = worktree.task_named(self.workspace, "1.1", self.ws / "main" / "app")
        self.assertEqual(task, "app#1.1")

    def test_a_name_without_one_repo_of_the_workspace_is_refused_naming_the_repos(self) -> None:
        for typed, said in (
            ("12.3", "lib, app"),
            ("web#12.3", "lib, app"),
            ("owner/web#12.3", "owner/web"),
        ):
            with self.subTest(typed=typed), self.assertRaisesRegex(Failure, said):
                worktree.task_named(self.workspace, typed, self.ws)


class PushTokenTest(unittest.TestCase):
    URL = "http://h.invalid:81/o/r.git"
    TOKEN = "ghs_made/up%2B+@:"

    @contextlib.contextmanager
    def pushing(self) -> Generator[tuple[Path, dict[str, str]]]:
        """(the token's file, git's environment) during a push."""
        token = environment.Secret(self.TOKEN, "a test")
        with (
            tempfile.TemporaryDirectory(prefix="a folder.") as folder,
            mock.patch.dict(os.environ, ENV, clear=True),
            mock.patch.object(tempfile, "tempdir", folder),
            feature.Writer(url=self.URL, token=lambda: token).push_env(folder) as added,
        ):
            (path,) = Path(folder).glob("epicycle-push.*/*")
            yield path, {**ENV, **added}

    def test_a_pushs_git_reads_the_token_from_a_private_file(self) -> None:
        with self.pushing() as (path, env):
            modes = [found.stat().st_mode & 0o777 for found in (path, path.parent)]
            self.assertEqual(modes, [0o600, 0o700])
            self.assertNotIn(self.TOKEN, " ".join(env.values()))
            said = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=http\nhost=h.invalid:81\n\n",
                capture_output=True,
                text=True,
                cwd=path.parent,
                env=env,
            ).stdout.splitlines()
        self.assertIn("username=x-access-token", said)
        self.assertIn(f"password={self.TOKEN}", said)

    def test_the_tokens_file_goes_before_the_handler_of_a_signal_that_stops_the_push_runs(
        self,
    ) -> None:
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signum=signum):
                held = []

                def handler(number: int, frame: object) -> None:
                    held.append((number, path.parent.exists()))

                self.addCleanup(signal.signal, signum, signal.signal(signum, handler))
                with self.pushing() as (path, _):
                    signal.raise_signal(signum)
                    self.assertEqual(held, [(signum, False)])
                self.assertIs(signal.getsignal(signum), handler)

    def test_a_push_removes_the_token_folders_older_than_an_hour(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary,
            mock.patch.object(tempfile, "tempdir", temporary),
        ):
            for name, age in (("0a", 3700), ("99998.0a", 3500), ("x.y", 0)):
                folder = Path(temporary) / f"epicycle-push.{name}"
                folder.mkdir()
                (folder / "credentials").touch()
                changed = time.time() - age
                os.utime(folder, (changed, changed))
            with feature.push_folder() as made:
                left = {folder.name for folder in Path(temporary).iterdir()}
                self.assertEqual(left, {"epicycle-push.99998.0a", "epicycle-push.x.y", made.name})

    def test_a_signal_ignored_before_the_push_leaves_the_tokens_file(self) -> None:
        self.addCleanup(signal.signal, signal.SIGHUP, signal.signal(signal.SIGHUP, signal.SIG_IGN))
        with self.pushing() as (path, _):
            signal.raise_signal(signal.SIGHUP)
            self.assertTrue(path.exists())


class PushRuleTest(unittest.TestCase):
    URL = "http://h.invalid/o/r.git"

    def test_epcs_push_takes_the_rule_git_takes_among_rules_of_equal_length(self) -> None:
        mapped = feature.config_env(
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
                git("init", "-q", cwd=folder)
                git("remote", "add", "probe", self.URL, cwd=folder)
                with open(Path(folder) / ".git" / "config", "a") as out:
                    out.write(text)
                for env in ({}, mapped):
                    wanted = subprocess.run(
                        ["git", "remote", "get-url", "--push", "probe"],
                        cwd=folder,
                        capture_output=True,
                        text=True,
                        env=dict(ENV, **env),
                    ).stdout.strip()
                    with mock.patch.dict(os.environ, ENV, clear=True):
                        self.assertEqual(feature.pushed_to(folder, self.URL, env)[0], wanted)
