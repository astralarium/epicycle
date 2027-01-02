"""epc sync on a workspace's worktrees and branches."""

from __future__ import annotations

import datetime
import fcntl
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
from pathlib import Path

from cases import STOPPED_SETUP
from cases import KitTest
from cases import WorktreeTestCase
from hoststub import HOOKLESS
from kit import EPC
from kit import commit
from kit import git
from kit import overtaken
from kit import release_epc
from kit import run
from kit import tmp
from kit import tree

from epicycle import environment
from epicycle import hooks
from epicycle import sync


class SyncTest(WorktreeTestCase):
    def sync(self, cwd: Path | None = None, ok: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.epc("sync", cwd=cwd or self.ws, check=False)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return result

    def push(self, checkout: Path, branch: str) -> None:
        git(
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
        self.epc("feature", "start", branch, "--repo", repo, *args, cwd=self.ws)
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

    def test_epc_sync_in_an_agents_session_whose_start_hook_did_not_run_says_so(self) -> None:
        ws = self.workspace("app")
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(self.dir / "claude"))
        agent = {**env, "EPICYCLE_AGENT": "", "CLAUDE_CODE_CHILD_SESSION": "1"}
        cloud = {**agent, "CLAUDE_CODE_REMOTE_SESSION_ID": "cse_first"}
        fix = "`epc agent settings > ~/.claude/settings.json`"
        for session, said, setup_script in (
            (agent, True, False),
            (cloud, True, True),
            ({**cloud, "EPICYCLE_AGENT": "1"}, False, False),
            ({**agent, "CLAUDE_CODE_CHILD_SESSION": ""}, False, False),
        ):
            with self.subTest(said=said, setup_script=setup_script):
                self.env = session
                out = self.sync(cwd=ws).stdout
                self.assertEqual("`--settings`" in out, said, out)
                self.assertEqual(fix in out, setup_script, out)

    def start_sync(self, **env: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-B", str(EPC), "sync"],
            cwd=self.ws,
            env={**self.env, **env},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

        def stop() -> None:
            # The group holds what the sync started, and stays while one of them runs.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.communicate()

        self.addCleanup(stop)
        return process

    def held_in_setup(self) -> tuple[subprocess.Popen[str], Path, Path]:
        """(a sync waiting in the setup of the peer it adds, the peer,
        the file whose creation ends the setup)."""
        held = 'if [ -n "$HOLD" ]; then while [ ! -e "$HOLD" ]; do sleep 0.05; done; fi'
        self.epc("clone", self.remote("app"), "--dir", "ws", cwd=self.outside)
        self.epc("repo", "add", self.remote("lib", setup=f"{STOPPED_SETUP}; {held}"), cwd=self.ws)
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=self.ws)
        peer, go = self.ws / "feat/x" / "lib", self.dir / "go"
        git("worktree", "unlock", peer, cwd=self.ws / "main" / "lib")
        git("worktree", "remove", peer, cwd=self.ws / "main" / "lib")
        self.log.unlink()
        first = self.start_sync(HOLD=str(go))
        deadline = time.monotonic() + 60
        while not (self.log.exists() and self.log.read_text()):
            self.assertIsNone(first.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return first, peer, go

    def test_syncs_started_during_a_sync_wait_for_it_and_succeed(self) -> None:
        first, peer, go = self.held_in_setup()
        others = [self.start_sync(), self.start_sync()]
        for other in others:
            assert other.stderr is not None
            self.assertIn("waiting for another `epc sync`", other.stderr.readline())
        go.touch()
        for process in (first, *others):
            out, err = process.communicate(timeout=120)
            self.assertEqual(process.returncode, 0, out + err)
        self.assertEqual(self.log.read_text().splitlines(), [f"setup {peer}"])

    def test_a_killed_sync_frees_the_lock_while_its_setup_runs_on(self) -> None:
        first, _, _ = self.held_in_setup()
        first.kill()
        first.wait()
        after = self.start_sync()
        _, err = after.communicate(timeout=120)
        self.assertNotIn("waiting for another", err)

    def test_a_sync_that_a_command_of_a_sync_starts_is_refused(self) -> None:
        # The inner sync's own prune, where one runs, starts no third.
        inner = 'INNER=1 epc sync; echo inner $? >>"$KIT_TEST_LOG"'
        prune = f'[ -n "$INNER" ] || {{ {inner}; }}'
        self.epc("clone", self.remote("app", prune=prune), "--dir", "ws", cwd=self.outside)
        self.log.unlink(missing_ok=True)
        outer = self.start_sync()
        out, err = outer.communicate(timeout=120)
        self.assertEqual(outer.returncode, 0, out + err)
        self.assertEqual(self.log.read_text().splitlines(), ["inner 1"])
        self.assertIn("take `epc sync` out of the command", err)

    def test_a_restarted_sync_waits_for_one_that_has_not_written_its_number(self) -> None:
        self.epc("clone", self.remote("app"), "--dir", "ws", cwd=self.outside)
        lock = self.ws / ".epicycle" / sync.LOCK
        lock.parent.mkdir(exist_ok=True)
        # A restarted sync finds its own number in the file and in its environment,
        # and the lock with the sync that has yet to write another.
        script = f'echo $$ >{shlex.quote(str(lock))}; {environment.SYNC.name}=$$ exec "$@"'
        command = ["sh", "-c", script, "sh", sys.executable, "-B", str(EPC), "sync"]
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            restarted = subprocess.Popen(
                command,
                cwd=self.ws,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(restarted.communicate)
            self.addCleanup(restarted.kill)
            assert restarted.stderr is not None
            self.assertIn("waiting for another `epc sync`", restarted.stderr.readline())
        out, err = restarted.communicate(timeout=120)
        self.assertEqual(restarted.returncode, 0, out + err)

    def test_a_sync_whose_lock_file_cannot_be_opened_names_it_and_does_its_work(self) -> None:
        self.epc("clone", self.remote("app"), "--dir", "ws", cwd=self.outside)
        lock = self.ws / ".epicycle" / sync.LOCK
        lock.unlink(missing_ok=True)
        lock.mkdir()
        self.assertIn(f"cannot open {lock.resolve()}", self.epc("sync", cwd=self.ws).stderr)

    def test_the_steps_stopped_after_the_switch_leave_a_branch_epc_feature_start_takes(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("switch", "-q", "-c", "feat/x", cwd=primary)
        self.commit(primary)
        self.follow(self.refused("feat/x", cwd=ws), until=" switch ")
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.assertTrue((ws / "feat/x" / "app" / "work.txt").is_file())

    def test_the_steps_for_a_primary_checkout_on_a_work_branch_move_the_branch_to_its_folder_with_its_work(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        primary, feature = ws / "main" / "lib", ws / "feat/x" / "lib"
        app = ws / "main" / "app"
        git("switch", "-q", "-c", "feat/x", cwd=app)
        self.commit(app)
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
        # The start of app puts a peer of lib where lib's own steps then put its branch.
        first = next(line for line in lines if line.startswith(f"epc: {app} "))
        self.follow(first + steps)
        self.assertTrue((ws / "feat/x" / "app" / "work.txt").is_file())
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
        # A lock left there keeps each fetch from setting it again.
        head_ref = primary / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        head_ref.parent.mkdir(parents=True, exist_ok=True)
        head_ref.with_name("HEAD.lock").touch()
        git("switch", "-q", "-c", "feat/x", cwd=primary)
        result = self.sync()
        self.assertFalse(head_ref.exists())
        self.assertIn(switch, result.stdout)
        self.assertNotIn("set-upstream-to", result.stdout + result.stderr)
        git("branch", "-q", "--set-upstream-to", "origin/main", cwd=primary)
        self.push_commit("app")
        head = self.head("HEAD", primary)
        self.assertIn(switch, self.sync().stdout)
        self.assertEqual(self.head("HEAD", primary), head)

    def test_the_steps_for_a_detached_primary_checkout_put_it_on_the_default_branch(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("switch", "-q", "--detach", cwd=primary)
        self.follow(self.sync(ok=False).stderr)
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.sync()

    def test_epc_sync_gives_steps_for_a_branch_under_main_and_none_for_main(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("push", "-q", "origin", "main:master", cwd=primary)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master", cwd=primary)
        self.assertNotIn("epc feature start", self.sync().stdout)
        git("branch", "-m", "main", "main/x", cwd=primary)
        self.commit(primary)
        lines = self.sync().stdout.splitlines()
        self.follow(next(line for line in lines if line.startswith(f"epc: {primary} ")))
        self.assertTrue((ws / "feat/x" / "app" / "work.txt").is_file())

    def test_epc_sync_names_a_dirty_feature_folder_beside_its_open_task(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        (ws / "feat/x" / "app" / "draft.txt").write_text("draft\n")
        out = self.sync().stdout
        self.assertIn(f"epc: kept {ws / 'feat/x'}: ", out)
        self.assertIn(f"{ws / 'feat/x' / 'app'} has uncommitted changes", out)

    def test_epc_sync_names_the_changes_of_a_task_worktree_whose_branch_is_gone(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        git("switch", "-q", "--detach", cwd=checkout)
        git("branch", "-q", "-D", "task/feat/x/app-1.1", cwd=checkout)
        (checkout / "draft.txt").write_text("draft\n")
        self.assertIn(f"{checkout} has uncommitted changes", self.sync().stdout)

    def test_epc_sync_names_a_task_worktree_git_cannot_read_and_goes_on(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        for task in ("app#1.1", "app#1.2"):
            self.epc("task", "start", task, "feat/x", cwd=ws)
        broken = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        (self.admin_of(broken) / "index").write_text("broken")
        result = self.sync(ok=False)
        self.assertIn(f"app#1.1 in {broken}:", result.stderr)
        self.assertIn("\napp#1.2 in progress: ", result.stdout)

    def test_epc_sync_fast_forwards_the_default_branch_under_a_stale_origin_head(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master", cwd=primary)
        commit = self.push_commit("app")
        self.sync()
        self.assertEqual(self.head("HEAD", primary), commit)

    def test_epc_sync_of_a_shared_config_clones_each_repo_and_an_agents_names_the_missing(
        self,
    ) -> None:
        ws = self.outside / "shared"
        ws.mkdir()
        repos = {name: {"remotes": {"origin": str(self.remote(name))}} for name in ("app", "lib")}
        (ws / "epicycle.json").write_text(json.dumps({"repos": repos}))
        out = self.sync(cwd=ws).stdout
        for name in repos:
            self.assertTrue((ws / "main" / name / ".git").is_dir(), name)
        named = [t.split()[1] for t in out.splitlines() if "names the setup" in t]
        self.assertEqual(named, list(repos))
        self.assertTrue((ws / ".claude").is_dir())
        self.assertFalse(self.log.exists())
        shutil.rmtree(ws / "main" / "lib")
        shutil.rmtree(ws / ".claude")
        self.env = dict(self.env, EPICYCLE_AGENT="1")
        out = self.sync(cwd=ws).stdout
        self.assertFalse((ws / "main" / "lib").exists())
        (command,) = re.findall(r"`(epc repo add [^`]+)`", out)
        self.assertEqual(
            shlex.split(command), ["epc", "repo", "add", repos["lib"]["remotes"]["origin"]]
        )
        self.assertTrue((ws / ".claude").is_dir())
        start = ("feature", "start", "feat/x", "--repo", "lib")
        refused = self.epc(*start, cwd=ws, check=False)
        self.assertIn(f"run `{command}`", refused.stderr)
        repos["lib"]["remotes"]["upstream"] = str(self.remote("up"))
        config = ws / "epicycle.json"
        config.write_text(json.dumps({"repos": repos}))
        listed = config.read_bytes()
        other = f"lib={self.remote('other')}"
        self.epc("repo", "add", other, cwd=ws, check=False)
        self.assertFalse((ws / "main" / "lib").exists())
        self.assertEqual(config.read_bytes(), listed)
        self.epc(*shlex.split(command)[1:], cwd=ws)
        lib = ws / "main" / "lib"
        for remote, url in repos["lib"]["remotes"].items():
            self.assertEqual(git("remote", "get-url", remote, cwd=lib), url)
        self.assertEqual(config.read_bytes(), listed)

    def test_a_sync_stopped_in_a_clone_sets_up_the_checkouts_cloned_ahead_of_it(self) -> None:
        ws = self.workspace("app")
        data = json.loads((ws / "epicycle.json").read_text())
        for name in ("lib", "web"):
            data["repos"][name] = {"remotes": {"origin": str(self.remote(name))}}
        (ws / "epicycle.json").write_text(json.dumps(data))
        # The clone of web stops the sync as Ctrl-C does.
        stub = self.dir / "stub" / "git"
        stub.parent.mkdir()
        real = shlex.quote(str(shutil.which("git")))
        stub.write_text(
            '#!/bin/sh\ncase " $* " in *" clone "*/web.git*) kill -INT $PPID; sleep 1; exit 1;; esac\n'
            f'exec {real} "$@"\n'
        )
        stub.chmod(0o755)
        self.env = dict(self.env, PATH=f"{stub.parent}{os.pathsep}{self.env['PATH']}")
        stopped = self.epc("sync", cwd=ws, check=False)
        self.assertEqual(stopped.returncode, 130, stopped.stdout + stopped.stderr)
        self.assertFalse((ws / "main" / "web" / ".git").exists())
        self.assertEqual(hooks.problems(ws / "main" / "lib"), [])

    def test_epc_sync_clones_a_repo_the_config_lists_and_the_disk_lacks(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        remote = self.remote("lib")
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["lib"] = {"remotes": {"origin": str(remote)}}
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.log.unlink()
        git("config", "hook.epc-pre-push.command", "true", cwd=ws / "main" / "app")
        out = self.sync().stdout
        self.assertEqual(hooks.problems(ws / "main" / "app"), [])
        primary = ws / "main" / "lib"
        self.assertIn(f"epc: cloned {remote} into {primary}", out)
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        peer = ws / "feat/x" / "lib"
        self.assertEqual(self.log.read_text().splitlines(), [f"setup {peer}"])
        self.assertEqual(hooks.problems(primary), [])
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
        with self.subTest("origin's fetches keep the records of sends, listed once"):
            self.sync()
            held = git("config", "--get-all", "remote.origin.fetch", cwd=primary).splitlines()
            self.assertEqual(held.count("+refs/epicycle/sent/*:refs/epicycle/sent/*"), 1)
        self.assertEqual(
            git("remote", "get-url", "mirror", cwd=primary), "https://example.invalid/mirror.git"
        )
        [kept] = [line for line in out.splitlines() if "https://example.invalid/other.git" in line]
        for value in ("mirror", str(primary), "https://example.invalid/mirror.git"):
            self.assertIn(value, kept)

    def test_epc_sync_passes_over_a_remote_that_the_global_config_alone_names_and_adds_a_listed_one(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        self.sync()
        before = self.sync().stdout
        personal = self.dir / "gitconfig"
        personal.write_text('[remote "upstream"]\n\tprune = true\n')
        self.env["GIT_CONFIG_GLOBAL"] = str(personal)
        self.assertEqual(self.sync().stdout, before)
        upstream = self.remote("upstream", own_config=False)
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["upstream"] = str(upstream)
        (ws / "epicycle.json").write_text(json.dumps(data))
        out = self.sync().stdout
        self.assertIn(f"epc: added the remote upstream {upstream} to {primary}", out)
        self.assertEqual(git("config", "remote.upstream.url", cwd=primary), str(upstream))

    def test_epc_sync_completes_a_listed_remote_that_the_clone_has_without_a_url(self) -> None:
        ws = self.workspace("app")
        primary, mirror = ws / "main" / "app", str(self.remote("mirror", own_config=False))
        data = json.loads((ws / "epicycle.json").read_text())
        data["repos"]["app"]["remotes"]["mirror"] = mirror
        (ws / "epicycle.json").write_text(json.dumps(data))
        every, own = (
            "+refs/heads/*:refs/remotes/mirror/*",
            "+refs/heads/main:refs/remotes/mirror/main",
        )
        for held, refs in ((("prune", "true"), every), (("fetch", own), own)):
            with self.subTest(held=held):
                git("config", f"remote.mirror.{held[0]}", held[1], cwd=primary)
                self.assertIn(f"added the remote mirror {mirror}", self.sync().stdout)
                self.assertEqual(
                    git("rev-parse", "refs/remotes/mirror/main", cwd=primary),
                    git("rev-parse", "refs/heads/main", cwd=Path(mirror)),
                )
                self.assertEqual(
                    git("config", "--get-all", "remote.mirror.fetch", cwd=primary), refs
                )
                self.assertNotIn("mirror", self.sync().stdout)
                git("remote", "remove", "mirror", cwd=primary)
        git("config", "remote.mirror.prune", "true", cwd=primary)
        real = shutil.which("git", path=self.env["PATH"])
        folder = Path(tempfile.mkdtemp(dir=self.dir))
        (folder / "git").write_text(
            f'#!/bin/sh\ncase " $* " in *" remote.mirror.$STOP "*) exit 1;; esac\nexec {real} "$@"\n'
        )
        (folder / "git").chmod(0o755)
        path = self.env["PATH"]
        for stop in ("url", "fetch +refs/heads/*:refs/remotes/mirror/*"):
            with self.subTest(stop=stop):
                self.env.update(PATH=f"{folder}{os.pathsep}{path}", STOP=stop)
                self.sync(ok=False)
                self.env["PATH"] = path
                self.assertIn(f"added the remote mirror {mirror}", self.sync().stdout)
                self.assertEqual(git("config", "remote.mirror.fetch", cwd=primary), every)
                git("config", "--unset", "remote.mirror.url", cwd=primary)
                git("config", "--unset", "remote.mirror.fetch", cwd=primary)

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

    def test_epc_sync_gives_a_step_that_works_for_each_folder_no_command_lists(self) -> None:
        ws = self.workspace("app")
        main = ws / "main"
        source = self.remote("stray")
        origin = json.loads((ws / "epicycle.json").read_text())["repos"]["app"]["remotes"]
        second, bare, tree = main / "second", main / "bare", main / "look"
        of_bare, side = main / "of-bare", self.dir / "side"
        run("git", "clone", "-q", origin["origin"], second, cwd=self.dir)
        git("worktree", "add", "-q", "-b", "side", side, cwd=second)
        git("worktree", "add", "-q", "-b", "inside", second / ".trees" / "inside", cwd=second)
        library = self.dir / "library.git"
        run("git", "clone", "-q", "--bare", source, library, cwd=self.dir)
        git("worktree", "add", "-q", "-b", "of-bare", of_bare, cwd=library)
        run("git", "clone", "-q", source, bare, cwd=self.dir)
        git("remote", "remove", "origin", cwd=bare)
        git("worktree", "add", "-q", "-b", "look", tree, cwd=main / "app")
        out = self.sync().stdout.splitlines()
        lines = {}
        for folder, named in (
            (second, ("app", f"move it out of {ws},", "worktree repair")),
            (bare, (f"`git -C {bare} remote add origin <url>`",)),
            (tree, (f"`git -C {main / 'app'} worktree move {tree} <new path>`",)),
            (of_bare, (f"`git -C {library} worktree move {of_bare} <new path>`",)),
        ):
            with self.subTest(folder=folder.name):
                [line] = [found for found in out if found.startswith(f"epc: {folder} ")]
                for value in named:
                    self.assertIn(value, line)
                self.assertNotIn("epc repo add", line)
                lines[folder] = line
        for folder in (tree, of_bare):
            move = lines[folder].split("`")[1].replace("<new path>", f"{self.dir}/{folder.name}")
            run(*shlex.split(move), cwd=self.dir)
        moved = self.dir / "second"
        shutil.move(second, moved)
        worktrees = (side, moved / ".trees" / "inside")
        repair = lines[second].split("`")[1].replace("<its new path>", str(moved))
        repair = repair.replace("<path of each worktree>", " ".join(map(str, worktrees)))
        run(*shlex.split(repair), cwd=self.dir)
        for worktree in worktrees:
            git("status", cwd=worktree)
        out = self.sync().stdout
        for folder in (second, tree, of_bare):
            self.assertNotIn(str(folder), out)

    def test_epc_sync_names_a_listed_repo_whose_name_differs_from_a_folder_only_in_case(
        self,
    ) -> None:
        ws = self.workspace("app")
        app, twin = ws / "main" / "app", ws / "main" / "App"
        app.rename(twin)
        # A disk that keeps case apart has room for a link, or for a new clone, beside the folder.
        folds = app.exists()
        for target in () if folds else ("App", "gone"):
            with self.subTest(target=target):
                app.symlink_to(target)
                out = self.epc("sync", cwd=ws, check=False).stdout
                self.assertIn(f"{twin} is a checkout that", out)
                self.assertNotIn("rename it", out)
                app.unlink()
        out = self.epc("sync", cwd=ws, check=False).stdout
        self.assertIn("rename it to app" if folds else f"move it out of {ws}", out)
        if not folds:
            shutil.rmtree(app)
        shutil.rmtree(ws / "main" / "App")
        run("git", "clone", "-q", self.remote("stray"), ws / "main" / "App", cwd=self.dir)
        out = self.epc("sync", cwd=ws, check=False).stdout.splitlines()
        [line] = [
            found
            for found in out
            if found.startswith(f"epc: {ws / 'main' / 'App'} ") and "does not list" in found
        ]
        self.assertIn("app", line.split("does not list")[1])
        self.assertIn(f"move it out of {ws}", line)
        self.assertNotIn(f"move it out of {ws / 'main'}", line)
        self.assertNotIn("rename", line)
        self.assertNotIn("epc repo add", line)

    def test_a_primary_checkout_with_a_git_file_is_named_with_a_step_that_frees_its_place(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary, aside = ws / "main" / "app", self.dir / "aside"
        shutil.rmtree(primary)
        origin = json.loads((ws / "epicycle.json").read_text())["repos"]["app"]["remotes"]
        run(
            *("git", "clone", "-q", "--separate-git-dir", aside, origin["origin"], primary),
            cwd=self.dir,
        )
        refused = self.sync(ok=False)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(f"{primary} ", refused.stderr)
        self.assertIn(f"move it out of {ws / 'main'}", refused.stderr)
        doctor = self.epc("doctor", cwd=ws, check=False)
        self.assertIn(f"move it out of {ws / 'main'}", doctor.stdout + doctor.stderr)
        shutil.move(primary, self.dir / "moved")
        outside, up = self.dir / "outside-app", "https://github.com/up/app"
        run("git", "clone", "-q", origin["origin"], outside, cwd=self.dir)
        git("worktree", "add", "-q", "-b", "lent", primary, cwd=outside)
        config = ws / "epicycle.json"
        data = json.loads(config.read_text())
        data["repos"]["app"]["remotes"]["upstream"] = up
        config.write_text(json.dumps(data))
        held = (outside / ".git" / "config").read_bytes()
        self.sync(ok=False)
        refused = self.epc("repo", "add", "--fork", up, cwd=ws, check=False)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(f"`git -C {outside} worktree move {primary} <new path>`", refused.stderr)
        self.assertEqual((outside / ".git" / "config").read_bytes(), held)

    def test_epc_sync_reports_a_checkout_the_config_omits_and_leaves_it_in_place(self) -> None:
        ws = self.workspace("app")
        stray = ws / "main" / "stray"
        run("git", "clone", "-q", self.remote("stray"), stray, cwd=self.dir)
        before = git("rev-parse", "HEAD", cwd=stray)
        out = self.sync().stdout
        self.assertIn(
            f"epc: {stray} is a checkout that the workspace's epicycle.json does not list",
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
        self.epc("feature", "take", "feat/x", cwd=ws)
        self.merge_on_remote("app", "feat/x")
        out = self.sync().stdout
        self.assertIn(f"epc: removed {ws / 'feat/x' / 'app'} and its branch feat/x", out)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def test_epc_sync_removes_a_merged_feature_whose_tasks_finished_by_a_push_before_the_local_move(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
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
        self.epc("feature", "start", "feat/y", "--base", "feat/x", cwd=ws)
        child = ws / "feat/y" / "app"
        self.commit(child)
        out = self.sync().stdout
        self.assertFalse((ws / "feat/x").exists())
        self.assertIn(
            f"epc: kept {ws / 'feat/y'}: feat/y of app has commits that are not on origin/main", out
        )
        self.assertEqual(git("branch", "--show-current", cwd=child), "feat/y")

    def test_epc_sync_keeps_a_fresh_feature_whose_branch_has_no_commits(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.push_commit("app")
        out = self.sync().stdout
        self.assertIn(
            f"epc: kept {ws / 'feat/x'}: feat/x of app has no commits",
            out,
        )
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "feat/x")
        (line,) = [t for t in out.splitlines() if f"kept {ws / 'feat/x'}: " in t]
        self.follow(line, cwd=ws)
        self.assertFalse((ws / "feat/x").exists())

    def test_epc_sync_keeps_a_fresh_feature_fast_forwarded_to_its_base(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        feature = ws / "feat/x" / "app"
        tip = self.push_commit("app")
        git("fetch", "-q", "origin", cwd=feature)
        git("merge", "-q", "--ff-only", "origin/main", cwd=feature)
        self.assertEqual(self.head("HEAD", feature), tip)
        out = self.sync().stdout
        for value in (
            f"epc: kept {ws / 'feat/x'}: ",
            f"`git -C {shlex.quote(str(ws / 'main' / 'app'))} push -u origin feat/x`",
            "`epc worktree remove feat/x`",
        ):
            self.assertIn(value, out)
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_sync_adds_the_default_peers_a_feature_folder_lacks(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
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
        self.epc("feature", "start", "feat/x", cwd=ws)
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
        self.epc("feature", "start", "feat/x", "--repo", "app,lib", cwd=ws)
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
        self.epc("feature", "start", "feat/x", "--repo", "app,lib", cwd=ws)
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

    def test_epc_sync_and_doctor_pass_over_a_deleted_worktree_the_user_locked_and_the_command_epc_feature_start_prints_removes_it(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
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
        self.epc("feature", "start", "feat/x", "--repo", "app,lib", cwd=ws)
        for repo in ("lib", "doc"):
            shutil.rmtree(ws / "feat/x" / repo)
        run = self.sync()
        self.assertEqual((run.stdout + run.stderr).count("whose folder is gone"), 1, run.stderr)
        self.assertFalse((ws / "feat/x" / "lib").exists())
        self.assertTrue((ws / "feat/x" / "doc" / ".git").is_file())

    def test_epc_feature_start_of_a_branch_whose_worktree_folder_is_gone_refuses_naming_repair(
        self,
    ) -> None:
        primary, recorded, _ = self.moved_by_hand()
        records = git("worktree", "list", "--porcelain", cwd=primary)
        stderr = self.refused("feat/x", cwd=primary.parents[1])
        self.assertIn(str(recorded), stderr)
        self.assertIn(f"git -C {primary} worktree repair", stderr)
        self.assertEqual(git("worktree", "list", "--porcelain", cwd=primary), records)

    def test_epc_feature_start_refuses_a_folder_git_records_for_another_branchs_gone_worktree(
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
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        peer, task_peer = ws / "feat/x" / "lib", ws / ".tasks" / "feat/x" / "app-1.1" / "lib"
        for target in (task_peer, peer):
            shutil.rmtree(target)
        out = self.sync().stdout
        self.assertIn(f"epc: added the peer {peer} at origin/main", out)
        self.assertIn(f"epc: added the peer {task_peer} at the HEAD of {peer}", out)
        self.assertNotIn(f"git -C {ws / 'main' / 'lib'} ", out)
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

    def test_epc_sync_removes_a_merged_feature_whose_epicycle_json_the_kit_refuses_and_names_the_file(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        feature = self.merged_feature()
        primary = ws / "main" / "app"
        config = json.loads((feature / "epicycle.json").read_text())
        (feature / "epicycle.json").write_text(json.dumps({**config, "gates": "true"}))
        git(
            *HOOKLESS,
            "commit",
            "-qam",
            "feat: break the config",
            cwd=feature,
        )
        self.push(feature, "feat/x")
        self.merge_on_remote("app", "feat/x")
        result = self.sync(ok=False)
        stderr = result.stderr
        self.assertRegex(stderr, rf"checkout\.teardown in {feature}: epicycle\.json.*gates")
        self.assertIn(f"cannot run checkout.prune in {primary}: ", stderr)
        self.assertIn(f"epc: removed the peer {ws / 'feat/x' / 'lib'}", result.stdout)
        self.assertFalse((ws / "feat/x").exists())
        self.assertNotIn("feat/x", self.branches(ws))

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

    def test_epc_sync_names_the_removal_of_a_merged_feature_whose_branch_has_no_start_commit(
        self,
    ) -> None:
        ws = self.workspace("app")
        feature = self.merged_feature()
        git("config", "--unset", "branch.feat/x.epicycleStart", cwd=ws / "main" / "app")
        out = self.sync().stdout
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        (line,) = [t for t in out.splitlines() if f"kept {ws / 'feat/x'}: " in t]
        self.follow(line, cwd=ws)
        self.assertFalse((ws / "feat/x").exists())
        self.assertEqual(self.branches(ws), ["main"])

    def moved_in(self, branch: str) -> Path:
        """A worktree of one commit on branch, made beside the workspace and moved to its place."""
        primary, beside = self.ws / "main" / "app", self.outside / "beside"
        at = self.ws / branch / "app"
        git("worktree", "add", "-q", "--no-track", "-b", branch, beside, "origin/main", cwd=primary)
        self.commit(beside, f"{branch.replace('/', '-')}.txt")
        at.parent.mkdir(parents=True)
        git("worktree", "move", beside, at, cwd=primary)
        return at

    def test_a_branch_moved_to_its_place_becomes_a_feature_that_epc_sync_removes_once_merged(
        self,
    ) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        fork = self.head("origin/main", primary)
        for branch, action in (("feat/x", "start"), ("feat/y", "take")):
            with self.subTest(action=action):
                at = self.moved_in(branch)
                if action == "take":
                    self.push(at, branch)
                    self.epc("feature", "take", branch, cwd=ws)
                else:
                    self.follow(self.epc("convert", "--dry-run", cwd=ws).stdout)
                self.assertEqual(self.branch_config(f"branch.{branch}.epicycleBase", at), "main")
                self.assertEqual(self.branch_config(f"branch.{branch}.epicycleStart", at), fork)
                if action == "start":
                    self.sync()
                    self.assertTrue(at.is_dir(), "unpushed work stays")
                    self.push(at, branch)
                self.sync()
                self.assertTrue(at.is_dir(), "unmerged work stays")
        for branch in ("feat/x", "feat/y"):
            self.merge_on_remote("app", branch)
        self.sync()
        for branch in ("feat/x", "feat/y"):
            self.assertFalse((ws / branch).exists())

    def test_epc_feature_start_leaves_the_users_lock_on_a_branch_at_its_place(self) -> None:
        ws = self.workspace("app")
        at = self.moved_in("feat/x")
        self.push(at, "feat/x")
        git("worktree", "lock", "--reason", "keep", at, cwd=ws / "main" / "app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.assertEqual((self.admin_of(at) / "locked").read_text().strip(), "keep")
        self.assertTrue(self.branch_config("branch.feat/x.epicycleStart", at))
        self.merge_on_remote("app", "feat/x")
        self.assertIn("worktree unlock", self.sync().stdout)
        self.assertTrue(at.is_dir())

    def test_a_branch_merged_before_epc_feature_start_keeps_its_folder(self) -> None:
        ws = self.workspace("app")
        at = self.moved_in("feat/x")
        self.push(at, "feat/x")
        self.merge_on_remote("app", "feat/x")
        (at / "wip.txt").write_text("wip\n")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleStart", at), self.head("HEAD", at)
        )
        self.sync()
        self.assertEqual((at / "wip.txt").read_text(), "wip\n")

    def test_epc_feature_start_makes_no_feature_of_the_default_branch_in_a_folder(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        at = self.moved_in("trunk")
        self.push(at, "trunk")
        git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=self.dir / "app.git")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk", cwd=primary)
        self.assertIn(str(at), self.refused("trunk", cwd=ws))
        self.assertEqual(self.branch_config("branch.trunk.epicycleStart", at), "")

    def test_epc_sync_keeps_a_fresh_feature_stacked_on_a_merged_base_whose_remote_branch_is_deleted(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.merged_feature()
        self.epc("feature", "start", "feat/y", "--base", "feat/x", cwd=ws)
        git(
            *HOOKLESS,
            "push",
            "-q",
            self.dir / "app.git",
            "--delete",
            "feat/x",
            cwd=ws / "main" / "app",
        )
        out = self.sync().stdout
        self.assertFalse((ws / "feat/x").exists())
        self.assertIn(f"epc: kept {ws / 'feat/y'}: feat/y of app has no commits", out)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/y" / "app"), "feat/y")

    def test_epc_sync_keeps_a_feature_folder_whose_worktree_holds_another_folders_branch(
        self,
    ) -> None:
        ws = self.workspace("app")
        feature = self.merged_feature()
        git("switch", "-q", "-c", "feat/z", cwd=feature)
        out = self.sync().stdout
        kept = next(line for line in out.splitlines() if f"kept {ws / 'feat/x'}:" in line)
        self.assertIn(f"{feature} has feat/z", kept)
        self.assertIn(f"`git -C {feature} switch feat/x`", kept)
        self.assertTrue(feature.is_dir())

    def test_epc_sync_adds_no_peer_where_the_repos_worktree_sits_in_another_folder(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", "--repo", "lib", cwd=ws)
        elsewhere = ws / "odd" / "app"
        elsewhere.parent.mkdir()
        git("worktree", "move", ws / "feat/x" / "app", elsewhere, cwd=ws / "main" / "app")
        self.sync()
        self.assertFalse((ws / "feat/x" / "app").exists())
        git("worktree", "move", elsewhere, ws / "feat/x" / "app", cwd=ws / "main" / "app")
        self.assertEqual(git("branch", "--show-current", cwd=ws / "feat/x" / "app"), "feat/x")

    def test_epc_sync_reports_once_a_folder_whose_branch_the_repo_lacks(self) -> None:
        ws, feature = self.feature()
        git("switch", "-q", "--detach", cwd=feature)
        git("branch", "-q", "-D", "feat/x", cwd=feature)
        out = self.sync().stdout
        self.assertEqual(out.count(f"epc: kept {ws / 'feat/x'}"), 1, out)
        self.assertIn("no local branch feat/x", out)
        self.assertTrue(feature.is_dir())

    def test_epc_sync_keeps_a_several_repo_feature_while_one_of_its_branches_is_unmerged(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        self.merged_feature("feat/x", "app", "--repo", "lib")
        self.commit(ws / "feat/x" / "lib")
        out = self.sync().stdout
        self.assertIn("feat/x of lib has commits that are not on origin/main", out)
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
        self.epc("feature", "start", "feat/x", cwd=ws)
        parent = ws / "feat/x" / "app"
        self.commit(parent, "parent.txt")
        self.push(parent, "feat/x")
        self.epc("feature", "start", "feat/y", "--base", "feat/x", cwd=ws)
        self.commit(ws / "feat/y" / "app", "child.txt")
        self.push(ws / "feat/y" / "app", "feat/y")
        git(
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
            f"epc: kept {ws / 'feat/x'}: feat/x of app has commits that are not on origin/main", out
        )

    def test_epc_sync_keeps_a_worktree_outside_the_layout_merged_branch_included(self) -> None:
        ws = self.workspace("app")
        primary = ws / "main" / "app"
        places = {"feat/o": ws / "odd" / "place" / "app", "feat/p": self.outside / "elsewhere"}
        for branch, place in places.items():
            git(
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
        self.assertIn(f"epc: kept {ws / 'feat/x'}: {feature} has uncommitted changes", out)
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

    def test_epc_sync_moves_a_clean_detached_peer_to_origins_default_branch(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
        peer = ws / "feat/x" / "lib"
        git("switch", "-q", "-c", "wip", cwd=peer)
        tip = self.push_commit("lib")
        self.sync()
        self.assertEqual(git("branch", "--show-current", cwd=peer), "wip")
        git("switch", "-q", "--detach", cwd=peer)
        out = self.sync().stdout
        self.assertIn(f"epc: moved the peer {peer} to origin/main", out)
        self.assertEqual(self.head("HEAD", peer), tip)
        self.assertEqual(git("branch", "--show-current", cwd=peer), "")
        self.assertTrue((self.admin_of(peer) / "locked").is_file())

    def test_epc_sync_without_a_remote_removes_worktrees_merged_into_the_local_branch(self) -> None:
        ws = self.workspace("app")
        self.epc("feature", "start", "feat/x", cwd=ws)
        self.commit(ws / "feat/x" / "app")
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
        result = self.sync(ok=False)
        self.assertIn("git fetch -q --prune origin: ", result.stderr)
        self.assertFalse((ws / "feat/x").exists())
        self.assertIn(
            f"epc: added the remote origin {self.dir / 'app.git'} to {primary}", result.stdout
        )
        self.assertEqual(
            self.head("origin/main", primary), git("rev-parse", "main", cwd=self.dir / "app.git")
        )

    def test_epc_sync_waits_for_the_workspaces_holder_and_keeps_the_repo_it_left(
        self,
    ) -> None:
        ws = self.workspace("app")
        path = ws / "epicycle.json"

        def holder() -> None:
            data = json.loads(path.read_text())
            data["repos"]["web"] = {"remotes": {"origin": "https://example.invalid/web.git"}}
            path.write_text(json.dumps(data))

        synced = overtaken(("sync",), self.env, ws, "workspace", str(ws), holder)
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertIn("@main/web/AGENTS.md", (ws / "AGENTS.md").read_text().splitlines())

    @unittest.skipIf(os.geteuid() == 0, "root writes any file")
    def test_epc_sync_names_a_read_only_file_of_the_harness_with_its_fix_and_goes_on(self) -> None:
        ws = self.workspace("app")
        agents, merged = ws / "AGENTS.md", self.merged_feature()
        agents.write_text("mine\n")
        agents.chmod(0o444)
        self.assertIn(f"`chmod u+w {agents}`", self.sync(ok=False).stderr)
        self.assertEqual(agents.read_text(), "mine\n")
        self.assertFalse(merged.exists())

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
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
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
        self.epc("doctor", "--fix", cwd=ws, check=False)
        for place in (ws / "feat/x" / "app", ws / ".tasks" / "feat/x" / "app-1.1" / "app"):
            self.assertIn(str(place), self.listed(ws / "main" / "app"))
            self.assertEqual(git("rev-parse", "--show-toplevel", cwd=place), str(place))
        self.assertEqual(draft.read_text(), "draft\n")

    def test_epc_sync_refuses_a_stale_record_of_another_repos_worktree_until_it_is_deleted(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        add = ("worktree", "add", "-q", "--detach")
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
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=ws)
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
        self.epc("doctor", "--fix", cwd=ws, check=False)
        self.assertTrue(feature.is_dir())
        self.assertEqual(git("for-each-ref", cwd=primary), refs)

    def test_epc_doctor_in_a_moved_workspace_names_epc_sync(self) -> None:
        ws = self.moved()
        stderr = self.epc("doctor", cwd=ws, check=False).stderr
        self.assertIn(
            f"main/app: git has the worktree {ws / 'feat/x' / 'app'} at "
            f"{self.ws / 'feat/x' / 'app'}, outside the workspace; "
            "run `epc sync`",
            stderr,
        )
        self.sync(cwd=ws)
        self.assertNotIn("run `epc sync`", self.epc("doctor", cwd=ws, check=False).stderr)

    def test_epc_doctor_names_no_moved_workspace_for_a_linked_worktree_outside_it(self) -> None:
        ws = self.workspace("app")
        git(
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


class NewerEpcTest(KitTest):
    """The workspace of the clone consumer, whose epc is older than what a commit asks for."""

    def setUp(self) -> None:
        super().setUp()
        self.main = self.consumer().resolve()
        self.ws = self.main.parent.parent
        origin = self.dir / "consumer.git"
        git("clone", "-q", "--bare", self.main, origin, cwd=self.dir)
        git("remote", "add", "origin", origin, cwd=self.main)
        git("fetch", "-q", "origin", cwd=self.main)
        git("branch", "-q", "--set-upstream-to", "origin/main", cwd=self.main)
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["origin"] = str(origin)
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")

    def sync(self, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return self.epc(self.ws, "sync", ok=ok)

    def needs_newer(self, checkout: Path) -> None:
        """Commits a minimum newer than the epc and an unknown field."""
        self.edit_config(checkout, minimum_version="v0.10.0", gates="true")
        commit(checkout, "chore: use a newer epc")

    def assert_newer_alone(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.stderr.count("v0.10.0"), 1, result.stderr)
        self.assertIn("`pipx install --force epicycle`", result.stderr)
        self.assertNotIn("gates", result.stderr)

    def push(self, checkout: Path, *refs: str) -> None:
        git(*HOOKLESS, "push", "-q", "-u", "origin", *refs, cwd=checkout)

    def merged(self) -> Path:
        """The worktree of consumer's merged feature feat/y, whose config needs a newer epc."""
        self.epc(self.ws, "feature", "start", "feat/y", "--repo", "consumer")
        feature = self.ws / "feat/y" / "consumer"
        self.edit_config(feature, minimum_version="v0.10.0")
        commit(feature, "feat: use a newer epc")
        self.push(feature, "feat/y")
        git(*HOOKLESS, "push", "-q", "origin", "feat/y:main", cwd=feature)
        return feature

    def add_lib(self) -> Path:
        """The primary checkout of a second repo."""
        origin, primary = self.dir / "lib.git", self.ws / "main" / "lib"
        git("init", "-q", "--bare", "-b", "main", origin, cwd=self.dir)
        git("clone", "-q", origin, primary, cwd=self.dir)
        (primary / "README.md").write_text("# lib\n")
        commit(primary, "chore: start")
        self.push(primary, "main")
        path = self.ws / "epicycle.json"
        config = json.loads(path.read_text())
        config["repos"]["lib"] = {"remotes": {"origin": str(origin)}}
        path.write_text(json.dumps(config, indent=2) + "\n")
        return primary

    def test_a_commit_a_push_and_a_task_finish_of_a_repo_that_needs_a_newer_epc_change_nothing_and_name_the_upgrade(
        self,
    ) -> None:
        self.epc(self.ws, "feature", "start", "feat/x")
        self.epc(self.ws, "task", "start", "consumer#1.1", "feat/x")
        checkout = self.ws / ".tasks" / "feat/x" / "consumer-1.1" / "consumer"
        self.edit_config(checkout, minimum_version="v0.10.0", gates="true")
        git("add", "-A", cwd=checkout)
        epc = release_epc(tmp(), self.release)
        env = dict(self.env, PATH=os.pathsep.join((str(epc.parent), self.env["PATH"])))

        def state() -> tuple[object, ...]:
            remote = git("for-each-ref", cwd=self.dir / "consumer.git")
            refs = git("for-each-ref", cwd=checkout)
            return remote, refs, tree(self.ws / "feat/x"), tree(checkout)

        def refused(*command: object, cwd: Path) -> None:
            before = state()
            result = run(*command, cwd=cwd, env=env, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(state(), before)
            self.assert_newer_alone(result)

        with self.subTest("a commit"):
            refused("git", "commit", "-qm", "chore: a change", cwd=checkout)
        git(*HOOKLESS, "commit", "-qm", "chore: a change", cwd=checkout)
        with self.subTest("a push"):
            refused("git", "push", "origin", "HEAD:refs/heads/feat/y", cwd=checkout)
        with self.subTest("epc task finish"):
            finish = ("task", "finish", "consumer#1.1", "-m", "chore: a change")
            refused(epc, *finish, cwd=self.ws)

    def test_epc_sync_and_epc_doctor_name_a_repo_that_needs_a_newer_epc_once_and_do_their_other_steps(
        self,
    ) -> None:
        merged = self.merged()
        lib, folder = self.add_lib(), self.ws / "feat/x"
        git("worktree", "add", "-q", "-b", "feat/x", folder / "lib", cwd=lib)
        peer = folder / "consumer"
        git("pull", "-q", "--ff-only", cwd=self.main)
        self.edit_config(self.main, checkout={"setup": "touch ready", "teardown": "true"})
        self.needs_newer(self.main)
        self.push(self.main, "main")
        skill = self.ws / ".claude" / "skills" / "skill-two"
        skill.unlink()
        examined = self.epc(self.ws, "doctor", ok=False)
        self.assert_newer_alone(examined)
        self.assertIn(".claude/skills/skill-two is missing", examined.stderr)
        for _ in range(2):
            synced = self.sync(ok=False)
            self.assert_newer_alone(synced)
            self.assertNotIn("feat/y", synced.stdout + synced.stderr)
            self.assertTrue(merged.is_dir())
            self.assertFalse(peer.exists())
        self.assertTrue(skill.exists())

        config = json.loads((self.main / "epicycle.json").read_text())
        del config["gates"]
        (self.main / "epicycle.json").write_text(json.dumps(config))
        commit(self.main, "chore: drop the field")
        self.push(self.main, "main")
        self.release = "v0.10.0"
        self.sync()
        self.assertFalse(merged.parent.exists())
        self.assertTrue((peer / "ready").is_file())

    def test_epc_sync_removes_a_merged_feature_that_holds_a_peer_of_a_repo_that_needs_a_newer_epc(
        self,
    ) -> None:
        torn = self.dir / "torn"
        self.edit_config(self.main, checkout={"teardown": f"touch '{torn}'"})
        commit(self.main, "chore: tear down")
        self.push(self.main, "main")
        self.add_lib()
        self.epc(self.ws, "feature", "start", "feat/x", "--repo", "lib")
        folder = self.ws / "feat/x"
        (folder / "lib" / "notes.txt").write_text("notes\n")
        commit(folder / "lib", "feat: add notes")
        self.push(folder / "lib", "feat/x")
        git(*HOOKLESS, "push", "-q", "origin", "feat/x:main", cwd=folder / "lib")
        peer = folder / "consumer"
        older = git("rev-parse", "HEAD", cwd=peer)
        self.needs_newer(self.main)
        self.push(self.main, "main")
        with self.subTest("a peer whose own config needs the newer epc stays with its folder"):
            git("switch", "-q", "--detach", "origin/main", cwd=peer)
            kept = self.sync(ok=False)
            self.assert_newer_alone(kept)
            self.assertIn(f"epc: kept {folder}: its peer {peer} ", kept.stdout)
            self.assertTrue((folder / "lib").is_dir())
            git("switch", "-q", "--detach", older, cwd=peer)
        self.assert_newer_alone(self.sync(ok=False))
        self.assertFalse(folder.exists())
        self.assertTrue(torn.is_file())

    def test_epc_sync_keeps_a_merged_feature_that_alone_needs_a_newer_epc_in_one_line(self) -> None:
        merged = self.merged()
        git("pull", "-q", "--ff-only", cwd=self.main)
        self.edit_config(self.main, minimum_version="v0.9.0")
        commit(self.main, "chore: work with the older epc again")
        self.push(self.main, "main")
        result = self.sync(ok=False)
        self.assert_newer_alone(result)
        self.assertIn(str(merged), result.stderr)
        self.assertNotIn("teardown", result.stderr)
        self.assertTrue(merged.is_dir())

    def test_epc_worktree_remove_keeps_a_merged_feature_that_needs_a_newer_epc(self) -> None:
        merged = self.merged()
        result = self.epc(self.ws, "worktree", "remove", "feat/y", ok=False)
        self.assert_newer_alone(result)
        self.assertIn(f"{merged}/epicycle.json", result.stderr)
        self.assertIn("`epc worktree remove feat/y` again", result.stderr)
        self.assertTrue(merged.is_dir())


class ClosedFolderTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def test_only_a_date_thirty_days_old_or_older_expires(self) -> None:
        today = datetime.date(2026, 3, 15)
        for name, expected in (
            ("2026-02-13", True),
            ("2025-01-01", True),
            ("2026-02-14", False),
            ("2026-03-15", False),
            ("2027-01-01", False),
            ("20250101", False),
            ("2025-W01-1", False),
            ("2025-02-30", False),
            ("2025-1-1", False),
            ("2025-01-01.2", False),
            ("app-12", False),
        ):
            with self.subTest(name):
                self.assertEqual(sync.expired(name, today), expected)

    def test_a_second_folder_of_an_item_on_one_day_keeps_both_their_files(self) -> None:
        closed, today = self.dir / ".closed", datetime.date(2026, 3, 15)
        moved = []
        for text in ("first", "second"):
            folder = self.dir / "app-12"
            folder.mkdir()
            (folder / "report.md").write_text(text)
            moved.append(sync.set_aside(folder, closed, today))
        self.assertEqual([path.name for path in moved], ["app-12", "app-12.2"])
        self.assertEqual([(path / "report.md").read_text() for path in moved], ["first", "second"])

    def test_no_folder_moves_through_a_link(self) -> None:
        closed, today = self.dir / ".closed", datetime.date(2026, 3, 15)
        folder, elsewhere = self.dir / "app-12", self.dir / "elsewhere"
        folder.mkdir()
        elsewhere.mkdir()
        closed.symlink_to(elsewhere)
        with self.assertRaises(OSError):
            sync.set_aside(folder, closed, today)
        self.assertTrue(folder.is_dir())
        self.assertEqual(list(elsewhere.iterdir()), [])


class ClosedFolderSyncTest(WorktreeTestCase):
    def dated(self, closed: Path, days: int) -> Path:
        path = closed / (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        (path / "app-1").mkdir(parents=True)
        return path

    def test_epc_sync_deletes_the_old_date_folders_and_follows_no_link(self) -> None:
        ws = self.workspace("app")
        notes, elsewhere = ws / ".notes", ws / "elsewhere"
        closed, behind = notes / ".closed", self.dated(elsewhere / ".closed", 40)
        old, recent = self.dated(closed, 31), self.dated(closed, 1)
        link = closed / "2000-01-01"
        link.symlink_to(behind)
        out = self.epc("sync", cwd=ws).stdout
        self.assertFalse(old.exists(), out)
        self.assertIn(str(old), out)
        self.assertTrue(recent.is_dir())
        self.assertTrue((behind / "app-1").is_dir(), out)
        shutil.rmtree(closed)
        closed.symlink_to(elsewhere / ".closed")
        self.epc("sync", cwd=ws)
        self.assertTrue((behind / "app-1").is_dir())
        shutil.rmtree(notes)
        notes.symlink_to(elsewhere)
        self.epc("sync", cwd=ws)
        self.assertTrue((behind / "app-1").is_dir())
