"""git as run_git runs it, against the settings and states of a repo that change what it says."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from cases import WorktreeTestCase
from kit import ENV
from kit import git
from kit import tmp

from epicycle import git as kit_git
from epicycle import sync
from epicycle import worktree

# A name that is not UTF-8, as git's index holds it.
NAME = os.fsdecode(b"caf\xe9.txt")


def track(checkout: Path, name: str) -> None:
    """Puts name in the index alone: some file systems take no such file."""
    blob = git("hash-object", "-w", "README.md", cwd=checkout)
    git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", cwd=checkout)


def repo(path: Path) -> Path:
    git("init", "-q", "-b", "main", path, cwd=path.parent)
    (path / "README.md").write_text("# app\n")
    git("add", "-A", cwd=path)
    git("commit", "-qm", "chore: start", cwd=path)
    return path


class GitCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=tmp()))
        self.user = self.dir / "gitconfig"
        self.user.write_text('[protocol "file"]\n\tallow = always\n')
        env = {**ENV, "GIT_CONFIG_GLOBAL": str(self.user), "GIT_CONFIG_NOSYSTEM": "1"}
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.source = repo(self.dir / "source")
        self.origin = self.dir / "origin.git"
        git("clone", "-q", "--bare", self.source, self.origin, cwd=self.dir)
        self.clone = self.dir / "clone"
        git("clone", "-q", self.origin, self.clone, cwd=self.dir)

    def configure(self, *settings: str) -> None:
        for setting in settings:
            git("config", "--file", self.user, *setting.split("="), cwd=self.dir)


class SettingsTest(GitCase):
    def renamed(self) -> object:
        git("branch", "-m", "main", "trunk", cwd=self.origin)
        kit_git.git("fetch", "-q", "--prune", "origin", cwd=self.clone)
        return kit_git.default_base(self.clone, "app")

    def remotes(self) -> object:
        kit_git.git("fetch", "-q", "origin", cwd=self.clone)
        return kit_git.git("remote", cwd=self.clone)

    def name(self) -> object:
        track(self.clone, NAME)
        return NAME in kit_git.git("ls-files", "--stage", "-z", cwd=self.clone)

    def signatures(self) -> object:
        self.configure("log.showSignature=true")
        return kit_git.git("config", "--get", "log.showSignature", cwd=self.clone)

    def lost_submodule(self) -> object:
        lib = repo(self.dir / "lib")
        git(
            "-c", "protocol.file.allow=always", "submodule", "add", "-q", lib, "lib", cwd=self.clone
        )
        git("commit", "-qm", "feat: take lib", cwd=self.clone)
        lib.rename(self.dir / "gone")
        self.configure("fetch.recurseSubmodules=true", "submodule.recurse=true")
        return kit_git.run_git(("fetch", "origin"), self.clone).returncode

    def locks(self) -> object:
        return kit_git.git("-c", "alias.locks=!echo $GIT_OPTIONAL_LOCKS", "locks", cwd=self.clone)

    def raw_status(self) -> object:
        index = self.clone / ".git" / "index"
        before = index.read_bytes()
        os.utime(self.clone / "README.md", (0, 0))
        worktree.raw("status", "--porcelain", cwd=self.clone)
        return index.read_bytes() == before

    def test_a_read_works_whatever_the_users_settings_and_the_repos_state(self) -> None:
        cases: tuple[tuple[str, Callable[[], object], object], ...] = (
            ("a renamed default branch", self.renamed, ("trunk", "refs/remotes/origin/trunk")),
            ("a clone with origin alone", self.remotes, "origin"),
            ("a name that is not UTF-8", self.name, True),
            ("signatures shown", self.signatures, "false"),
            ("a submodule whose remote is gone", self.lost_submodule, 0),
            ("optional locks", self.locks, "0"),
            ("the index after a status of raw", self.raw_status, True),
        )
        for case, read, expected in cases:
            with self.subTest(case):
                self.setUp()
                self.assertEqual(read(), expected)


class OneLineTest(GitCase):
    def said(self, *args: object, cwd: Path) -> str:
        result = subprocess.run(
            ["git", *map(str, args)], cwd=cwd, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return result.stderr

    def test_one_line_keeps_each_reason_and_file_of_gits_refusals_and_no_hint(self) -> None:
        def hook() -> str:
            script = self.origin / "hooks" / "pre-receive"
            script.write_text("#!/bin/sh\necho 'not today' >&2\nexit 1\n")
            script.chmod(0o755)
            git("commit", "-qm", "feat: more", "--allow-empty", cwd=self.clone)
            said = self.said("push", "origin", "main", cwd=self.clone)
            script.unlink()
            return said

        def switch() -> str:
            git("switch", "-q", "-c", "other", cwd=self.clone)
            (self.clone / "new.txt").write_text("theirs\n")
            git("add", "new.txt", cwd=self.clone)
            git("commit", "-qm", "feat: new", cwd=self.clone)
            git("switch", "-q", "main", cwd=self.clone)
            (self.clone / "new.txt").write_text("mine\n")
            return self.said("switch", "other", cwd=self.clone)

        def behind() -> str:
            git("commit", "-qm", "feat: theirs", "--allow-empty", cwd=self.source)
            git("push", "-q", "-f", self.origin, "main", cwd=self.source)
            said = self.said("push", "origin", "main", cwd=self.clone)
            self.assertIn("hint:", said)
            return said

        for refused, kept in (
            (hook, ("not today", "pre-receive hook declined", "failed to push")),
            (switch, ("would be overwritten", "new.txt", "Aborting")),
            (behind, ("! [rejected]", "failed to push")),
        ):
            with self.subTest(refused.__name__):
                line = kit_git.one_line(refused())
                for text in kept:
                    self.assertIn(text, line)
                self.assertNotIn("hint:", line)
                self.assertNotIn("\n", line)


class LimitTest(GitCase):
    def transport(self, script: str) -> None:
        """Serves origin over ssh by script, which gets ssh's arguments."""
        ssh = self.dir / "ssh"
        ssh.write_text(f"#!/bin/sh\n{script}\n")
        ssh.chmod(0o755)
        os.environ.update(GIT_SSH_COMMAND=shlex.quote(str(ssh)), GIT_SSH_VARIANT="ssh")
        git("remote", "set-url", "origin", "git.example.invalid:app.git", cwd=self.clone)

    def hanging(self) -> tuple[str, Path]:
        """(a script for transport that records itself and its parent and hangs, the record)."""
        pids = self.dir / "pids"
        return f'echo "$$ $PPID" >{shlex.quote(str(pids))}\nexec sleep 60', pids

    def ended(self, pids: Path) -> None:
        for pid in map(int, pids.read_text().split()):
            with self.subTest(pid=pid), self.assertRaises(ProcessLookupError):
                for _ in range(100):
                    os.kill(pid, 0)
                    time.sleep(0.05)

    def test_a_fetch_past_its_limit_ends_with_its_transport_and_names_the_command(self) -> None:
        script, pids = self.hanging()
        self.transport(script)
        start = time.monotonic()
        with mock.patch.dict(kit_git.SECONDS, {"fetch": 3}):
            with self.assertRaises(kit_git.Failure) as raised:
                kit_git.git("fetch", "origin", cwd=self.clone)
        self.assertLess(time.monotonic() - start, 30)
        self.assertIn("3 seconds", str(raised.exception))
        self.assertIn(
            f"`git -C {shlex.quote(str(self.clone))} fetch origin`", str(raised.exception)
        )
        self.ended(pids)

    def test_a_fetch_runs_past_the_limit_of_ls_remote(self) -> None:
        self.transport(f"sleep 2\nexec git upload-pack {shlex.quote(str(self.origin))}")
        with mock.patch.dict(kit_git.SECONDS, {"ls-remote": 1}):
            kit_git.git("fetch", "origin", cwd=self.clone)

    def test_an_interrupt_ends_a_command_with_a_limit_and_its_transport(self) -> None:
        script, pids = self.hanging()
        # The interrupt reaches this process alone, with the transport running.
        interrupt = f"(sleep 2; kill -INT {os.getpid()}) >/dev/null 2>&1 &"
        self.transport(f"{interrupt}\n{script}")
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        start = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            kit_git.ls_remote(self.clone, "origin")
        self.assertLess(time.monotonic() - start, 30)
        self.ended(pids)

    def test_a_command_that_asks_no_remote_has_no_limit(self) -> None:
        with mock.patch.dict(kit_git.SECONDS, {"fetch": 0.001, "ls-remote": 0.001}):
            url = kit_git.git("ls-remote", "--get-url", "origin", cwd=self.clone)
            git("branch", "spare", cwd=self.clone)
            with mock.patch.object(worktree.layout, "path", return_value=self.clone):
                held = worktree.in_use(mock.Mock(), "app", "spare", "again")
        self.assertEqual((url, held), (str(self.origin), None))

    def test_a_limit_holds_where_a_process_that_left_git_holds_its_pipes(self) -> None:
        held = self.dir / "held"
        self.transport(f"( sleep 30 & echo $! >{shlex.quote(str(held))} )\nsleep 30")
        start = time.monotonic()
        with mock.patch.dict(kit_git.SECONDS, {"ls-remote": 2}):
            with self.assertRaises(kit_git.Failure):
                kit_git.ls_remote(self.clone, "origin")
        self.assertLess(time.monotonic() - start, 15)
        os.kill(int(held.read_text()), signal.SIGKILL)

    def test_epc_syncs_first_fetch_of_a_remote_it_adds_has_no_limit_and_its_set_head_has_one(
        self,
    ) -> None:
        origin, first = shlex.quote(str(self.origin)), shlex.quote(str(self.dir / "first"))
        script, pids = self.hanging()
        # The first connection outlasts the limit of a fetch, and the second, set-head's, hangs.
        self.transport(
            f"test -e {first} || {{ touch {first}; sleep 2; exec git upload-pack {origin}; }}\n"
            f"{script}"
        )
        listed = {"origin": str(self.origin), "fork": "git.example.invalid:app.git"}
        ws = mock.Mock(repos={"app": {"remotes": listed}})
        git("remote", "set-url", "origin", self.origin, cwd=self.clone)
        start = time.monotonic()
        with mock.patch.dict(kit_git.SECONDS, {"fetch": 1, "ls-remote": 3}):
            self.assertEqual(sync.match_remotes(ws, "app", self.clone), [])
        self.assertLess(time.monotonic() - start, 30)
        git("rev-parse", "--verify", "refs/remotes/fork/main", cwd=self.clone)
        self.ended(pids)


class UnreadableNameTest(WorktreeTestCase):
    def test_epc_next_and_epc_sync_read_a_name_that_is_not_utf8(self) -> None:
        ws, feature = self.feature()
        track(feature, NAME)
        git("update-index", "--skip-worktree", NAME, cwd=feature)
        git("commit", "-qm", "feat: add a name", "--no-verify", cwd=feature)
        git("push", "-q", "--no-verify", "origin", "HEAD:main", cwd=feature)
        for command in ("next", "sync"):
            with self.subTest(command):
                result = self.epc(command, cwd=ws, check=False)
                self.assertNotIn("Traceback", result.stderr)
