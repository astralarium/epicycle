"""The machine's check turn (lib/epicycle/lock.py): one command at a time under the cache folder."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from typing import TextIO
from unittest import mock

from test_bootstrap import checkout
from test_bootstrap import workspace
from test_epicycle import ENV
from test_epicycle import ROOT
from test_epicycle import git

from epicycle import launcher
from epicycle import layout
from epicycle import lock

# `DRIVER [--watch] [--ignore-hup] [--refuse-flock] [--status=<file>] -- <command>...`: a take.
# --status records its exit status, os._exit's included.
DRIVER = r"""
import errno, fcntl, os, signal, sys
args = sys.argv[1:]
flags, command = args[:args.index("--")], args[args.index("--") + 1:]
signal.signal(signal.SIGTERM, signal.SIG_DFL)
signal.signal(signal.SIGHUP, signal.SIG_IGN if "--ignore-hup" in flags else signal.SIG_DFL)
signal.signal(signal.SIGINT, signal.default_int_handler)
status_file = next((flag.split("=", 1)[1] for flag in flags if flag.startswith("--status=")), None)
def record(status):
    if status_file:
        with open(status_file, "w") as f:
            f.write(str(status))
real_exit = os._exit
def recorded_exit(status):
    record(status)
    real_exit(status)
os._exit = recorded_exit
if "--refuse-flock" in flags:
    def refused(fd, operation):
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
    fcntl.flock = refused
from epicycle import lock
status = lock.take(command, watch="--watch" in flags)
record(status)
sys.exit(status)
"""

# `PROBE <spec>`, spec a JSON object: logs `start <name> held|free` and `end <name>`.
# release: a file it waits for, exiting 1 once the file's folder is gone.
PROBE = r"""
import fcntl, json, os, signal, subprocess, sys, time
spec = json.loads(sys.argv[1])
def append(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    os.write(fd, text.encode())
    os.close(fd)
if spec.get("signals"):
    hup = signal.getsignal(signal.SIGHUP)
    append(spec["signals"], "hup " + ("ignored" if hup is signal.SIG_IGN else "default") + "\n")
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, lambda signum, frame: append(spec["signals"], f"got {signum}\n"))
state = "held"
if spec.get("check"):
    fd = os.open(spec["check"], os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = "free"
    except OSError:
        pass
    os.close(fd)
if spec.get("env"):
    with open(spec["env"], "w") as f:
        json.dump({"cwd": os.getcwd(), "env": dict(os.environ)}, f)
if spec.get("echo"):
    sys.stdout.write("out " + sys.stdin.read())
    sys.stderr.write("err\n")
if spec.get("leave"):
    left = subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=False)
    append(spec["leave"], str(left.pid))
if spec.get("log"):
    append(spec["log"], f"start {spec['name']} {state}\n")
if spec.get("kill"):
    os.kill(os.getpid(), spec["kill"])
while spec.get("release") and not os.path.exists(spec["release"]):
    if not os.path.isdir(os.path.dirname(spec["release"])):
        sys.exit(1)
    time.sleep(0.02)
time.sleep(spec.get("sleep", 0))
if spec.get("log"):
    append(spec["log"], f"end {spec['name']}\n")
sys.exit(spec.get("exit", 0))
"""

# `PARENT <pid file> <command>...`: runs the command as a child, writes its pid and waits.
PARENT = r"""
import subprocess, sys, time
child = subprocess.Popen(sys.argv[2:])
with open(sys.argv[1], "w") as f:
    f.write(str(child.pid))
time.sleep(600)
"""

# Seconds a test allows a process to act: on a signal, on its parent's death,
# or from its waiting line to its lock call where /proc/locks is missing.
MARGIN = 0.5
# Linux's table of file locks: a held lock's line,
# then a `->` line for each waiter in serving order.
# A line ends in the pid, `<major>:<minor>:<inode>` and the range.
LOCKS = Path("/proc/locks")
TIMEOUT = 20
HOLDER_LINE = r"(?P<where>.+), since (?P<since>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d), pid (?P<pid>\d+)"
CLEAN = {k: v for k, v in ENV.items() if k not in (lock.MARKER, "XDG_CACHE_HOME")}


class Take:
    def __init__(
        self, process: subprocess.Popen[bytes], out: Path | None, err: Path | None
    ) -> None:
        self.process, self.out, self.err = process, out, err
        self.pid = process.pid

    def stderr(self) -> str:
        assert self.err is not None
        return self.err.read_text() if self.err.exists() else ""


class LockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-lock-test.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.cache = self.dir / "cache"
        self.check = self.cache / "lock" / "check"
        self.holder = self.cache / "lock" / "holder"
        self.log = self.dir / "log"
        self.env = dict(CLEAN, EPICYCLE_CACHE=str(self.cache), PYTHONPATH=str(ROOT / "lib"))
        self.processes = []
        self.addCleanup(self.stop_all)
        self.takes = 0

    def stop_all(self) -> None:
        for name in {p.name for p in self.dir.glob("spec-*")}:
            (self.dir / f"release-{name[len('spec-') :]}").touch()
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait()
        for left in self.dir.glob("left-*"):
            try:
                os.kill(int(left.read_text()), signal.SIGKILL)
            except (ValueError, OSError):
                pass

    def probe(self, name: str, release: bool = True, **spec: object) -> list[str]:
        (self.dir / f"spec-{name}").touch()
        spec = dict(dict(name=name, log=str(self.log), check=str(self.check)), **spec)
        if release:
            spec["release"] = str(self.dir / f"release-{name}")
        return [sys.executable, "-B", "-c", PROBE, json.dumps(spec)]

    def release(self, name: str) -> None:
        (self.dir / f"release-{name}").touch()

    def driver(self, command: Sequence[str | Path], flags: Sequence[str] = ()) -> list[str | Path]:
        return [sys.executable, "-B", "-c", DRIVER, *flags, "--", *command]

    def start(
        self,
        command: Sequence[str | Path],
        flags: Sequence[str] = (),
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        parent: Path | str | None = None,
    ) -> Take:
        self.takes += 1
        out, err = self.dir / f"out-{self.takes}", self.dir / f"err-{self.takes}"
        argv = self.driver(command, flags)
        if parent:
            argv = [sys.executable, "-B", "-c", PARENT, str(parent), *argv]
        with open(out, "w") as stdout, open(err, "w") as stderr:
            process = subprocess.Popen(
                argv,
                cwd=cwd or self.dir,
                env=env or self.env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
            )
        self.processes.append(process)
        return Take(process, out, err)

    def finish(self, take: Take) -> int:
        return take.process.wait(timeout=TIMEOUT)

    def until(self, predicate: Callable[[], object], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.02)

    def logged(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def started(self, name: str) -> None:
        self.until(
            lambda: any(line.startswith(f"start {name} ") for line in self.logged()),
            f"{name} to start",
        )

    def waiting(self, take: Take) -> None:
        self.until(lambda: "waiting for" in take.stderr(), "the waiting line")

    def starts(self) -> list[str]:
        return [line.split()[1] for line in self.logged() if line.startswith("start ")]

    def held(self, check: Path | None = None) -> bool | None:
        fd = os.open(check or self.check, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError as error:
            if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return True
            raise
        finally:
            os.close(fd)

    def hold(self, cache: Path | None = None, line: str = "") -> TextIO:
        """Returns the open lock file, whose closing frees the lock."""
        folder = (cache or self.cache) / "lock"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "holder").write_text(line)
        held = open(folder / "check", "a")
        fcntl.flock(held, fcntl.LOCK_EX)
        self.addCleanup(held.close)
        return held

    def holding(self, name: str = "holder", cwd: Path | None = None) -> Take:
        take = self.start(self.probe(name), cwd=cwd)
        self.started(name)
        return take

    def queue(self, pids: Collection[int]) -> list[int]:
        fields = (line.split() for line in LOCKS.read_text().splitlines())
        return [int(f[-4]) for f in fields if "->" in f and f[-4].isdigit() and int(f[-4]) in pids]

    def queued(self, *pids: int, gone: Iterable[int] = ()) -> None:
        """Waits until the waiters of pids hold their places in that order, and gone have left."""
        # After a kill Linux wakes every waiter behind it, each re-queuing once it runs.
        # A lock freed or a second kill meanwhile serves them out of arrival order.
        if LOCKS.exists():
            read = set(pids) | set(gone)
            try:
                self.until(lambda: self.queue(read) == list(pids), f"the queue {list(pids)}")
            except AssertionError as error:
                raise AssertionError(f"{error}; it holds {self.queue(read)}") from None
        else:
            time.sleep(MARGIN)

    def paced(self, *names: str, ahead: Iterable[int] = ()) -> dict[str, Take]:
        takes, pids = {}, list(ahead)
        for name in names:
            takes[name] = self.start(self.probe(name, release=False, sleep=0.1))
            self.waiting(takes[name])
            pids.append(takes[name].pid)
            self.queued(*pids)
        return takes

    def environment(self, name: str) -> dict[str, Any]:
        return json.loads((self.dir / f"env-{name}").read_text())

    def marker(self, pid: int, check: Path | None = None) -> str:
        return f"{pid}:{os.path.realpath(check or self.check)}"


class TakeTest(LockTest):
    def test_a_command_run_in_a_turn_runs_while_the_launcher_holds_an_exclusive_flock_on_lock_check_of_the_cache_folder(
        self,
    ) -> None:
        take = self.holding()
        self.assertEqual(self.logged(), ["start holder held"])
        self.assertTrue(self.held())
        self.release("holder")
        self.assertEqual(self.finish(take), 0)
        self.assertFalse(self.held())

    def test_the_cache_folder_is_epicycle_cache_else_xdg_cache_home_epicycle_else_home_cache_epicycle_for_the_lock_and_for_the_launchers_releases_alike(
        self,
    ) -> None:
        home, xdg, own = self.dir / "home", self.dir / "xdg", self.dir / "own"
        cases = (
            ({"EPICYCLE_CACHE": str(own), "XDG_CACHE_HOME": str(xdg)}, own),
            ({"XDG_CACHE_HOME": str(xdg)}, xdg / "epicycle"),
            ({}, home / ".cache" / "epicycle"),
        )
        for variables, expected in cases:
            env = dict(
                {k: v for k, v in self.env.items() if k != "EPICYCLE_CACHE"},
                HOME=str(home),
                **variables,
            )
            with self.subTest(variables=sorted(variables)):
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(layout.cache_folder(), expected)
                    self.assertEqual(launcher.Releases().cache, expected)
                self.check = expected / "lock" / "check"
                take = self.start(self.probe(f"cache-{len(variables)}", release=False), env=env)
                self.assertEqual(self.finish(take), 0, take.stderr())
                self.assertEqual(self.logged()[-2], f"start cache-{len(variables)} held")

    def test_a_take_under_a_relative_epicycle_cache_locks_the_folders_absolute_real_path_and_its_marker_holds_that_path(
        self,
    ) -> None:
        (self.dir / "real").mkdir()
        (self.dir / "link").symlink_to(self.dir / "real")
        (self.dir / "work").mkdir()
        self.check = self.dir / "real" / "cache" / "lock" / "check"
        env = dict(self.env, EPICYCLE_CACHE="../link/cache")
        take = self.start(
            self.probe("relative", release=False, env=str(self.dir / "env-relative")),
            cwd=self.dir / "work",
            env=env,
        )
        self.assertEqual(self.finish(take), 0, take.stderr())
        self.assertEqual(self.logged()[0], "start relative held")
        self.assertEqual(
            self.environment("relative")["env"][lock.MARKER], f"{take.pid}:{self.check}"
        )

    def test_a_take_creates_the_lock_folder_and_its_files_where_they_are_missing(self) -> None:
        self.assertFalse(self.cache.exists())
        take = self.start(self.probe("first", release=False))
        self.assertEqual(self.finish(take), 0, take.stderr())
        self.assertTrue(self.check.is_file())
        self.assertTrue(self.holder.is_file())
        self.check.unlink()
        self.holder.unlink()
        take = self.start(self.probe("second", release=False))
        self.assertEqual(self.finish(take), 0, take.stderr())
        self.assertEqual(sorted(p.name for p in self.check.parent.iterdir()), ["check", "holder"])

    def test_two_commands_in_two_workspaces_run_one_after_the_other(self) -> None:
        first, second = workspace(self.dir / "one", "v0.9.0"), workspace(self.dir / "two", "v0.9.0")
        takes = [
            self.start(self.probe(name, release=False, sleep=0.5), cwd=ws / "main" / "app")
            for name, ws in (("one", first), ("two", second))
        ]
        for take in takes:
            self.assertEqual(self.finish(take), 0, take.stderr())
        runs = [line.split()[:2] for line in self.logged()]
        self.assertIn(
            runs,
            (
                [["start", "one"], ["end", "one"], ["start", "two"], ["end", "two"]],
                [["start", "two"], ["end", "two"], ["start", "one"], ["end", "one"]],
            ),
        )

    def test_a_take_that_finds_the_lock_free_prints_no_waiting_line(self) -> None:
        take = self.start(self.probe("free", release=False))
        self.assertEqual(self.finish(take), 0)
        self.assertEqual(take.stderr(), "")

    def assert_waiting_line(self, where: str, cwd: Path) -> None:
        before = datetime.now().replace(microsecond=0)
        take = self.holding(cwd=cwd)
        waiter = self.start(self.probe("waiter", release=False))
        self.waiting(waiter)
        self.release("holder")
        self.assertEqual(self.finish(waiter), 0)
        line = waiter.stderr()
        match = re.fullmatch(rf"epc: waiting for the check of {HOLDER_LINE}\n", line)
        self.assertIsNotNone(match, line)
        assert match is not None
        self.assertEqual(match["where"], where)
        self.assertEqual(int(match["pid"]), take.pid)
        self.assertTrue(
            before <= datetime.strptime(match["since"], "%Y-%m-%d %H:%M:%S") <= datetime.now()
        )
        self.finish(take)

    def test_a_waiting_take_prints_one_line_naming_the_holders_branch_its_workspace_its_turns_start_date_and_time_and_its_pid_once(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assert_waiting_line(f"feat/data in {ws}", cwd=ws / "feat-data" / "app" / "src")

    def test_a_waiting_take_names_a_holder_on_a_detached_head_by_its_checkouts_path_within_the_workspace(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        git("checkout", "-q", "--detach", cwd=ws / "feat-data" / "app")
        self.assert_waiting_line(f"feat-data/app in {ws}", cwd=ws / "feat-data" / "app" / "src")

    def test_a_waiting_take_names_a_holder_outside_a_workspace_by_its_checkouts_root(self) -> None:
        project = checkout(self.dir / "project")
        self.assert_waiting_line(f"main in {project}", cwd=project / "src")

    def test_a_take_whose_current_directory_was_removed_runs_its_command_its_holders_line_naming_no_current_directory(
        self,
    ) -> None:
        gone = self.dir / "gone"
        gone.mkdir()
        argv = ["sh", "-c", 'rmdir "$PWD" && exec "$@"', "sh", *self.driver(self.probe("gone"))]
        take = Take(
            subprocess.Popen(
                argv,
                cwd=gone,
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            ),
            None,
            None,
        )
        self.processes.append(take.process)
        self.started("gone")
        self.assertRegex(
            self.holder.read_text(), rf"\Ano current directory, since .+, pid {take.pid}\n\Z"
        )
        self.release("gone")
        _, err = take.process.communicate(timeout=TIMEOUT)
        self.assertEqual((take.process.returncode, err), (0, b""))

    def test_a_waiting_take_prints_waiting_for_another_check_where_holder_is_empty(self) -> None:
        held = self.hold()
        waiter = self.start(self.probe("waiter", release=False))
        self.waiting(waiter)
        held.close()
        self.assertEqual(self.finish(waiter), 0)
        self.assertEqual(waiter.stderr(), "epc: waiting for another check\n")

    def test_holder_holds_the_holders_line_during_the_turn_is_empty_after_it_and_both_files_stay_the_same_files(
        self,
    ) -> None:
        self.finish(self.start(self.probe("first", release=False)))
        files = [os.stat(path).st_ino for path in (self.check, self.holder)]
        take = self.holding()
        self.assertRegex(self.holder.read_text(), rf"\A{HOLDER_LINE}\n\Z")
        self.assertTrue(self.holder.read_text().endswith(f", pid {take.pid}\n"))
        self.assertEqual([os.stat(path).st_ino for path in (self.check, self.holder)], files)
        self.release("holder")
        self.assertEqual(self.finish(take), 0)
        self.assertEqual(self.holder.read_text(), "")
        self.assertEqual([os.stat(path).st_ino for path in (self.check, self.holder)], files)

    def test_a_failing_command_returns_its_exit_status_frees_the_lock_and_empties_holder(
        self,
    ) -> None:
        take = self.start(self.probe("failing", release=False, exit=3))
        self.assertEqual(self.finish(take), 3)
        self.assertFalse(self.held())
        self.assertEqual(self.holder.read_text(), "")

    def test_a_command_ended_by_a_signal_returns_128_plus_the_signals_number(self) -> None:
        take = self.start(self.probe("signalled", release=False, kill=int(signal.SIGUSR1)))
        self.assertEqual(self.finish(take), 128 + signal.SIGUSR1)
        self.assertFalse(self.held())

    def test_a_termination_or_a_hangup_sent_to_the_launcher_during_its_command_reaches_the_command_and_the_lock_is_freed_once_the_command_ends(
        self,
    ) -> None:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                name, signals = signum.name, self.dir / f"signals-{signum.name}"
                take = self.start(self.probe(name, signals=str(signals), exit=5))
                self.started(name)
                take.process.send_signal(signum)
                self.until(lambda: f"got {int(signum)}" in signals.read_text(), "the passed signal")
                self.assertTrue(self.held())
                self.assertIsNone(take.process.poll())
                self.release(name)
                self.assertEqual(self.finish(take), 5)
                self.assertFalse(self.held())

    def test_an_interrupt_sent_to_the_launcher_during_its_command_leaves_the_turn_held_until_the_command_ends_and_the_launcher_returns_the_commands_status(
        self,
    ) -> None:
        signals = self.dir / "signals"
        take = self.start(self.probe("interrupted", signals=str(signals), exit=4))
        self.started("interrupted")
        take.process.send_signal(signal.SIGINT)
        time.sleep(MARGIN)
        self.assertIsNone(take.process.poll())
        self.assertTrue(self.held())
        self.release("interrupted")
        self.assertEqual(self.finish(take), 4)
        self.assertFalse(self.held())
        self.assertEqual(signals.read_text(), "hup default\n")

    def test_a_launcher_started_with_hangups_ignored_passes_none_on_and_its_command_keeps_them_ignored(
        self,
    ) -> None:
        signals = self.dir / "signals"
        take = self.start(self.probe("nohup", signals=str(signals)), flags=("--ignore-hup",))
        self.started("nohup")
        take.process.send_signal(signal.SIGHUP)
        time.sleep(MARGIN)
        self.assertIsNone(take.process.poll())
        self.release("nohup")
        self.assertEqual(self.finish(take), 0)
        self.assertEqual(signals.read_text(), "hup ignored\n")

    def test_the_command_runs_from_the_current_directory_with_the_callers_environment_and_streams_plus_the_marker(
        self,
    ) -> None:
        (self.dir / "work").mkdir()
        env = dict(self.env, PROBE_VARIABLE="value")
        command = self.probe("streams", release=False, echo=True, env=str(self.dir / "env-streams"))
        result = subprocess.run(
            self.driver(command),
            cwd=self.dir / "work",
            env=env,
            input="in\n",
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr), (0, "out in\n", "err\n")
        )
        seen = self.environment("streams")
        self.assertEqual(seen["cwd"], str(self.dir / "work"))
        marker = seen["env"].pop(lock.MARKER)
        self.assertRegex(marker, rf"\A[0-9]+:{re.escape(str(self.check))}\Z")
        self.assertEqual(seen["env"], env)

    def test_a_take_inside_a_turn_its_marker_holding_the_holders_pid_and_its_locks_path_runs_at_once(
        self,
    ) -> None:
        holder = self.holding()
        line = self.holder.read_text()
        nested = self.start(
            self.probe("nested", release=False),
            env=dict(self.env, **{lock.MARKER: self.marker(holder.pid)}),
        )
        self.assertEqual(self.finish(nested), 0)
        self.assertEqual(nested.stderr(), "")
        self.assertEqual(self.starts(), ["holder", "nested"])
        self.assertEqual(self.holder.read_text(), line)
        self.assertIsNone(holder.process.poll())
        self.release("holder")
        self.finish(holder)

    def test_a_take_inside_a_turn_that_dropped_its_environment_runs_at_once_the_holder_is_its_ancestor(
        self,
    ) -> None:
        inner = self.driver(self.probe("inner", release=False, env=str(self.dir / "env-inner")))
        # The shell forks the inner take,
        # as it runs a command after it: the holder is a grandparent.
        take = self.start(["sh", "-c", '"$@"; true', "sh", "env", "-u", lock.MARKER, *inner])
        self.assertEqual(self.finish(take), 0, take.stderr())
        self.assertEqual(take.stderr(), "")
        self.assertEqual(self.logged(), ["start inner held", "end inner"])
        self.assertEqual(self.environment("inner")["env"][lock.MARKER], self.marker(take.pid))

    def test_a_take_carrying_the_marker_of_an_ended_turn_waits_for_the_current_holder(self) -> None:
        ended = self.start(self.probe("ended", release=False, env=str(self.dir / "env-ended")))
        self.assertEqual(self.finish(ended), 0)
        marker = self.environment("ended")["env"][lock.MARKER]
        holder = self.holding()
        late = self.start(
            self.probe("late", release=False), env=dict(self.env, **{lock.MARKER: marker})
        )
        self.waiting(late)
        self.assertIn(f"pid {holder.pid}", late.stderr())
        self.release("holder")
        self.assertEqual(self.finish(late), 0)
        self.assertEqual(self.starts(), ["ended", "holder", "late"])

    def test_a_take_carrying_the_marker_of_a_dead_holder_still_named_in_holder_waits_for_the_lock(
        self,
    ) -> None:
        dead = subprocess.Popen(["true"])
        dead.wait()
        held = self.hold(line=f"main in {self.dir}, since 2026-01-01 00:00:00, pid {dead.pid}\n")
        late = self.start(
            self.probe("late", release=False, env=str(self.dir / "env-late")),
            env=dict(self.env, **{lock.MARKER: self.marker(dead.pid)}),
        )
        self.waiting(late)
        time.sleep(MARGIN)
        self.assertEqual(self.starts(), [])
        held.close()
        self.assertEqual(self.finish(late), 0)
        self.assertEqual(self.logged()[0], "start late held")
        self.assertEqual(self.environment("late")["env"][lock.MARKER], self.marker(late.pid))

    def test_a_take_outside_a_turn_with_no_marker_and_no_ancestor_holding_the_lock_waits(
        self,
    ) -> None:
        holder = self.holding()
        outside = self.start(self.probe("outside", release=False))
        self.waiting(outside)
        time.sleep(MARGIN)
        self.assertEqual(self.starts(), ["holder"])
        self.release("holder")
        self.assertEqual(self.finish(outside), 0)
        self.assertEqual(self.starts(), ["holder", "outside"])
        self.finish(holder)

    def test_a_take_that_finds_the_marker_while_the_lock_is_free_takes_the_lock(self) -> None:
        take = self.start(
            self.probe("marked", env=str(self.dir / "env-marked")),
            env=dict(self.env, **{lock.MARKER: self.marker(os.getpid())}),
        )
        self.started("marked")
        self.assertTrue(self.held())
        self.assertTrue(self.holder.read_text().endswith(f", pid {take.pid}\n"))
        self.assertEqual(self.environment("marked")["env"][lock.MARKER], self.marker(take.pid))
        self.release("marked")
        self.assertEqual(self.finish(take), 0)

    def test_a_take_whose_marker_names_another_lock_takes_its_own(self) -> None:
        other = self.dir / "other"
        other_check = other / "lock" / "check"
        sleeper = subprocess.Popen(["sleep", "60"])
        self.processes.append(sleeper)
        held = self.hold(
            other, f"main in {self.dir}, since 2026-01-01 00:00:00, pid {sleeper.pid}\n"
        )
        env = dict(self.env, EPICYCLE_CACHE=str(other), **{lock.MARKER: self.marker(sleeper.pid)})
        take = self.start(
            self.probe("own", release=False, check=str(other_check), env=str(self.dir / "env-own")),
            env=env,
        )
        self.waiting(take)
        time.sleep(MARGIN)
        self.assertEqual(self.starts(), [])
        held.close()
        self.assertEqual(self.finish(take), 0)
        self.assertEqual(self.logged()[0], "start own held")
        self.assertEqual(
            self.environment("own")["env"][lock.MARKER], self.marker(take.pid, other_check)
        )

    @unittest.skipIf(os.geteuid() == 0, "root writes any folder")
    def test_a_lock_folder_that_cannot_be_written_refuses_in_one_line_naming_the_path_the_error_and_allow_writes_to_the_folder(
        self,
    ) -> None:
        for shape in ("cache folder", "lock folder"):
            with self.subTest(shape):
                closed = self.dir / shape.replace(" ", "-")
                closed.mkdir()
                cache = closed / "cache" if shape == "cache folder" else closed
                if shape == "lock folder":
                    (closed / "lock").mkdir()
                    closed = closed / "lock"
                closed.chmod(0o555)
                self.addCleanup(closed.chmod, 0o755)
                take = self.start(
                    self.probe("unwritten", release=False),
                    env=dict(self.env, EPICYCLE_CACHE=str(cache)),
                )
                self.assertEqual(self.finish(take), lock.REFUSED)
                failed = cache if shape == "cache folder" else cache / "lock" / "check"
                self.assertEqual(
                    take.stderr(),
                    f"epc: cannot write {failed}: Permission denied; "
                    f"allow writes to {cache / 'lock'}\n",
                )
                self.assertEqual(self.logged(), [])

    def test_a_flock_the_file_system_refuses_refuses_in_one_line_naming_the_path_the_error_and_set_epicycle_cache_to_a_local_folder(
        self,
    ) -> None:
        take = self.start(self.probe("refused", release=False), flags=("--refuse-flock",))
        self.assertEqual(self.finish(take), lock.REFUSED)
        self.assertEqual(
            take.stderr(),
            f"epc: cannot lock {self.check}: {os.strerror(errno.ENOLCK)}; "
            "set EPICYCLE_CACHE to a local folder\n",
        )
        self.assertEqual(self.logged(), [])

    def test_no_take_runs_its_command_outside_the_lock(self) -> None:
        names = ("a", "b", "c", "d")
        takes = [self.start(self.probe(name, release=False, sleep=0.2)) for name in names]
        for take in takes:
            self.assertEqual(self.finish(take), 0, take.stderr())
        logged = self.logged()
        self.assertEqual(len(logged), 2 * len(names))
        for start, end in zip(logged[::2], logged[1::2]):
            name = start.split()[1]
            self.assertEqual((start, end), (f"start {name} held", f"end {name}"))

    def test_a_probe_waiting_for_its_release_exits_once_its_folder_is_gone(self) -> None:
        folder = self.dir / "gone"
        folder.mkdir()
        spec = json.dumps({"release": str(folder / "release")})
        probe = subprocess.Popen([sys.executable, "-B", "-c", PROBE, spec])
        self.addCleanup(probe.kill)
        shutil.rmtree(folder)
        self.assertEqual(probe.wait(timeout=TIMEOUT), 1)


class OrderTest(LockTest):
    def test_paced_waiters_take_the_lock_in_the_order_they_arrived(self) -> None:
        held = self.hold()
        takes = self.paced("a", "b", "c", "d")
        held.close()
        for take in takes.values():
            self.assertEqual(self.finish(take), 0)
        self.assertEqual(self.starts(), ["a", "b", "c", "d"])

    def test_a_waiter_killed_while_it_waits_leaves_the_order_of_the_rest(self) -> None:
        held = self.hold()
        takes = self.paced("a", "b", "c", "d")
        takes["b"].process.kill()
        self.assertEqual(self.finish(takes["b"]), -signal.SIGKILL)
        self.queued(*(takes[name].pid for name in "acd"))
        held.close()
        for name in "acd":
            self.assertEqual(self.finish(takes[name]), 0)
        self.assertEqual(self.starts(), ["a", "c", "d"])

    def test_a_termination_or_a_hangup_sent_to_a_waiting_take_ends_it_its_command_unrun_and_the_rest_keep_their_order(
        self,
    ) -> None:
        held = self.hold()
        takes = self.paced("a", "b", "c", "d")
        takes["a"].process.send_signal(signal.SIGTERM)
        self.assertEqual(self.finish(takes["a"]), -signal.SIGTERM)
        self.queued(*(takes[name].pid for name in "bcd"))
        takes["c"].process.send_signal(signal.SIGHUP)
        self.assertEqual(self.finish(takes["c"]), -signal.SIGHUP)
        self.queued(takes["b"].pid, takes["d"].pid)
        held.close()
        for name in "bd":
            self.assertEqual(self.finish(takes[name]), 0)
        self.assertEqual(self.starts(), ["b", "d"])

    def test_an_interrupt_sent_to_a_waiting_take_ends_it_its_command_unrun(self) -> None:
        held = self.hold()
        takes = self.paced("a", "b")
        takes["a"].process.send_signal(signal.SIGINT)
        self.assertEqual(self.finish(takes["a"]), -signal.SIGINT)
        self.queued(takes["b"].pid)
        held.close()
        self.assertEqual(self.finish(takes["b"]), 0)
        self.assertEqual(self.starts(), ["b"])

    def child_pid(self, name: str) -> int:
        pid_file = self.dir / f"parent-{name}"
        self.until(lambda: pid_file.exists() and pid_file.read_text(), f"the pid of {name}")
        return int(pid_file.read_text())

    def test_a_waiting_take_that_watches_its_parent_leaves_the_queue_with_exit_status_75_once_the_parent_is_killed_and_runs_no_command(
        self,
    ) -> None:
        held = self.hold()
        status = self.dir / "status"
        parent = self.start(
            self.probe("watching", release=False),
            flags=("--watch", f"--status={status}"),
            parent=self.dir / "parent-watching",
        )
        # The take under PARENT writes its waiting line to the parent's stderr.
        self.waiting(parent)
        watching = self.child_pid("watching")
        self.queued(watching)
        after = self.paced("after", ahead=(watching,))["after"]
        parent.process.kill()
        parent.process.wait()
        self.until(lambda: status.exists() and status.read_text(), "the watching take's exit")
        self.assertEqual(status.read_text(), str(lock.REFUSED))
        self.assertIn(lock.PARENT_GONE, parent.stderr())
        self.queued(after.pid, gone=(watching,))
        held.close()
        self.assertEqual(self.finish(after), 0)
        self.assertEqual(self.starts(), ["after"])

    def test_a_waiting_take_that_watches_no_parent_keeps_its_place_once_its_parent_is_gone_and_runs_its_command_in_its_turn(
        self,
    ) -> None:
        held = self.hold()
        status = self.dir / "status"
        parent = self.start(
            self.probe("orphan", release=False, sleep=0.1),
            flags=(f"--status={status}",),
            parent=self.dir / "parent-orphan",
        )
        self.waiting(parent)
        orphan = self.child_pid("orphan")
        self.queued(orphan)
        after = self.paced("after", ahead=(orphan,))["after"]
        parent.process.kill()
        parent.process.wait()
        time.sleep(MARGIN)
        self.queued(orphan, after.pid)
        held.close()
        self.assertEqual(self.finish(after), 0)
        self.until(lambda: status.exists() and status.read_text(), "the orphan's exit")
        self.assertEqual(status.read_text(), "0")
        self.assertEqual(self.starts(), ["orphan", "after"])

    def test_a_commands_process_left_running_after_its_launcher_is_killed_holds_the_turn_until_it_exits(
        self,
    ) -> None:
        holder = self.holding()
        waiter = self.start(self.probe("next", release=False))
        self.waiting(waiter)
        holder.process.kill()
        self.assertEqual(self.finish(holder), -signal.SIGKILL)
        time.sleep(MARGIN)
        self.assertTrue(self.held())
        self.assertEqual(self.starts(), ["holder"])
        self.release("holder")
        self.assertEqual(self.finish(waiter), 0)
        self.assertEqual(
            self.logged(), ["start holder held", "end holder", "start next held", "end next"]
        )

    def test_a_take_waiting_on_a_turn_whose_launcher_is_gone_names_lsof_on_the_lock_file_else_fuser(
        self,
    ) -> None:
        holder = self.holding()
        line = self.holder.read_text().strip()
        holder.process.kill()
        self.finish(holder)
        tools = self.dir / "tools"
        tools.mkdir()
        for path, lister in (
            (self.env["PATH"], "lsof" if shutil.which("lsof", path=self.env["PATH"]) else "fuser"),
            (str(tools), "fuser"),
        ):
            with self.subTest(lister=lister, path=path):
                waiter = self.start(
                    self.probe(f"next-{lister}", release=False), env=dict(self.env, PATH=path)
                )
                self.waiting(waiter)
                waiter.process.kill()
                self.finish(waiter)
                self.assertEqual(
                    waiter.stderr(),
                    f"epc: waiting for the check of {line}, its launcher gone; the "
                    f"processes holding the turn: {lister} {self.check}\n",
                )
        self.release("holder")

    def test_a_process_left_running_after_the_launcher_passes_on_a_termination_holds_no_turn(
        self,
    ) -> None:
        left = self.dir / "left-passing"
        take = self.start(self.probe("passing", leave=str(left)))
        self.started("passing")
        take.process.send_signal(signal.SIGTERM)
        self.assertEqual(self.finish(take), 128 + signal.SIGTERM)
        os.kill(int(left.read_text()), 0)
        self.assertFalse(self.held())
        later = self.start(self.probe("later", release=False))
        self.assertEqual(self.finish(later), 0)
        self.assertEqual(later.stderr(), "")

    def test_a_process_that_a_command_leaves_running_after_the_command_exits_holds_no_turn(
        self,
    ) -> None:
        left = self.dir / "left-sleep"
        first = self.start(self.probe("leaving", release=False, leave=str(left)))
        self.assertEqual(self.finish(first), 0)
        os.kill(int(left.read_text()), 0)
        self.assertFalse(self.held())
        later = self.start(self.probe("later", release=False))
        self.assertEqual(self.finish(later), 0)
        self.assertEqual(later.stderr(), "")

    def test_a_take_started_by_a_process_holding_the_turns_descriptor_after_its_launcher_is_gone_runs_at_once(
        self,
    ) -> None:
        ready, go = self.dir / "ready", self.dir / "go"
        nested = self.driver(self.probe("nested", release=False))
        outer = self.start(
            [
                "sh",
                "-c",
                'touch "$1"; while [ ! -e "$2" ]; do sleep 0.02; done; shift 2; exec "$@"',
                "sh",
                ready,
                go,
                *nested,
            ]
        )
        self.until(ready.exists, "the outer command")
        outer.process.kill()
        self.finish(outer)
        self.assertTrue(self.held())
        go.touch()
        self.until(lambda: "end nested" in self.logged(), "the nested take")
        self.assertEqual(self.logged(), ["start nested held", "end nested"])
        self.assertEqual(outer.stderr(), "")
        self.until(lambda: not self.held(), "the turn to free")

    def test_a_take_that_finds_the_lock_freed_after_its_first_try_takes_the_turn_and_releases_it(
        self,
    ) -> None:
        script = (
            "import fcntl, os, sys\n"
            "from epicycle import lock\n"
            "folder, check, holder = lock.lock_paths()\n"
            "folder.mkdir(parents=True, exist_ok=True)\n"
            "os.dup2(os.open(check, os.O_RDWR | os.O_CREAT), 20)\n"
            "real, tries = lock.try_lock, []\n"
            "def first_held(fd, path):\n"
            "    tries.append(1)\n"
            "    return False if len(tries) == 1 else real(fd, path)\n"
            "lock.try_lock = first_held\n"
            "status = lock.take([sys.executable, '-c', 'print(1)'])\n"
            "other = os.open(check, os.O_RDWR)\n"
            "try:\n"
            "    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    free = True\n"
            "except OSError:\n"
            "    free = False\n"
            "print(status, free, holder.read_text() == '')\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((result.stdout, result.stderr), ("1\n0 True True\n", ""))

    def test_a_command_that_redirects_descriptor_3_keeps_the_turn(self) -> None:
        redirect = " ".join(f"{fd}</dev/null" for fd in range(3, 10))
        take = self.start(
            ["sh", "-c", f'exec {redirect}; exec "$@"', "sh", *self.probe("redirected")]
        )
        self.started("redirected")
        take.process.kill()
        self.finish(take)
        self.assertTrue(self.held())
        self.release("redirected")
        self.until(lambda: "end redirected" in self.logged(), "the command's end")
        self.until(lambda: not self.held(), "the turn to free")


if __name__ == "__main__":
    unittest.main()
