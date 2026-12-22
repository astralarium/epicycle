"""The checks `epc` runs in the machine's check turn (lib/epicycle/worktree.py)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import test_worktree
from test_epicycle import EPC
from test_epicycle import KIT_BIN
from test_epicycle import ROOT
from test_epicycle import git
from test_hooks import restricted_path
from test_tracking import ENV as HOST_ENV
from test_tracking import REPO
from test_tracking import HostCase
from test_tracking import git as host_git

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402
from epicycle import worktree  # noqa: E402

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
    time.sleep(0.02)
if len(sys.argv) > 3:
    open(sys.argv[3], "w").close()
"""

# `IGNORING <started> <release>`: ignores a termination, writes its pid to started,
# then waits for release.
IGNORING = r"""
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1] + ".part", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".part", sys.argv[1])
while not os.path.exists(sys.argv[2]):
    time.sleep(0.02)
"""

# `CLEANUP <started> <log> <seconds> <release>`: writes its pid to started and waits for release.
# On a termination or hangup it appends TERM to log, cleans up for seconds,
# appends exit and exits 1.
CLEANUP = r"""
import os, signal, sys, time
def clean(signum, frame):
    with open(sys.argv[2], "a") as f:
        f.write("TERM\n")
    time.sleep(float(sys.argv[3]))
    with open(sys.argv[2], "a") as f:
        f.write("exit\n")
    os._exit(1)
signal.signal(signal.SIGTERM, clean)
signal.signal(signal.SIGHUP, clean)
with open(sys.argv[1] + ".part", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".part", sys.argv[1])
while not os.path.exists(sys.argv[4]):
    time.sleep(0.02)
"""

# `DAEMON <left> <started> <release>`:
# starts `sleep 60` in its own session through a child that exits,
# the sleep holding this process's descriptors.
# Writes the sleep's pid to left, marks started and waits for release.
DAEMON = r"""
import os, subprocess, sys, time
start = ("import subprocess; print(subprocess.Popen(['sleep', '60'], start_new_session=True, close_fds=False, "
         "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)")
left = subprocess.run([sys.executable, "-c", start], close_fds=False, stdout=subprocess.PIPE, text=True).stdout
with open(sys.argv[1], "w") as f:
    f.write(left.strip())
open(sys.argv[2], "w").close()
while not os.path.exists(sys.argv[3]):
    time.sleep(0.02)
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

# `TAGGED <head> <tail>`: prints how many processes, zombies left out, hold the tag head + tail
# in their command line, which its own arguments leave out.
# Reads /proc where it exists, else ps.
TAGGED = r"""
import os, subprocess, sys
tag = sys.argv[1] + sys.argv[2]
listed = []
if os.path.isdir("/proc/self"):
    for name in os.listdir("/proc"):
        try:
            with open(f"/proc/{name}/stat") as stat:
                data = stat.read()
            with open(f"/proc/{name}/cmdline") as cmdline:
                command = cmdline.read().replace("\0", " ")
        except OSError:
            continue
        if name.isdigit():
            listed.append(data[data.rindex(")") + 2:].split()[0] + " " + command)
else:
    listed = subprocess.run(["ps", "-A", "-o", "stat=,command="], capture_output=True, text=True).stdout.splitlines()
print(sum(1 for line in listed if tag in line and not line.split()[0].startswith("Z")))
"""

# `JOB <lib> <started> <release>`: starts a job in its own session as the kit starts a suite job.
# The job's process waits for release and writes its pid to started, then waits to be killed.
JOB = r"""
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from epicycle import lock
wait = "import os, sys, time\nwhile not os.path.exists(sys.argv[2]):\n    time.sleep(0.02)"
write = "import os, sys\nopen(sys.argv[1], 'w').write(str(os.getpid()))\n"
subprocess.Popen([sys.executable, "-c", write + wait, sys.argv[2], sys.argv[3]], start_new_session=True,
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 pass_fds=lock.turn_fds())
time.sleep(60)
"""

TIMEOUT = 60
WAITING = "epc: waiting for the check of "
MESSAGE = "feat: land the work"


def setUpModule() -> None:
    test_worktree.setUpModule()


def tearDownModule() -> None:
    test_worktree.tearDownModule()


def records(record: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []


class TurnCase(test_worktree.WorktreeTestCase):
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

    def hooked(self, check: str) -> tuple[Path, Path]:
        """(the feature worktree, the task worktree)."""
        ws, feature = self.feature()
        self.set_check(feature, check)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat-x" / "app-1.1" / "app"
        self.commit(checkout)
        return feature, checkout

    def set_check(self, feature: Path, check: str) -> None:
        data = json.loads((feature / "epicycle.json").read_text())
        data["check"] = check
        (feature / "epicycle.json").write_text(json.dumps(data))
        git("-c", "core.hooksPath=/dev/null", "commit", "-qam", "chore: set the check", cwd=feature)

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
            f"; feat/x stays at {head[:12]}: merge feat/x into {branch} in {checkout}, fix the failure there, then "
            f"run `epc task finish {task} feat/x -m <message>` again",
            stderr,
        )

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
        self.assertNotIn("fix the failure there", stderr)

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

    def ended_before_the_next_take(self, pid: int) -> None:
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


class WorktreeCheckTurnTest(TurnCase):
    def checked_merge(self) -> Path:
        """The feature worktree."""
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = {"commit": "true", "merge": self.probe()}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("worktree", "add", "feat/x", cwd=self.ws)
        self.commit(self.ws / "feat-x" / "plain")
        return self.ws / "feat-x" / "plain"

    def test_epc_worktree_check_runs_check_merge_in_a_turn_after_a_turn_another_command_holds(
        self,
    ) -> None:
        self.checked_merge()
        status, out, err = self.waits(self.epc_argv("worktree", "check", "feat/x"), self.ws)
        self.assertEqual(status, 0, out + err)
        self.in_turn()

    def test_a_refusal_by_the_lock_in_epc_worktree_check_leaves_the_head_unchecked_and_names_its_rerun(
        self,
    ) -> None:
        feature = self.checked_merge()
        head = self.head("HEAD", feature)
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        result = subprocess.run(
            [str(a) for a in self.epc_argv("worktree", "check", "feat/x")],
            cwd=self.ws,
            env=dict(self.env, EPICYCLE_CACHE=str(blocked / "cache")),
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        (line,) = result.stderr.splitlines()
        self.assertTrue(
            line.startswith(
                f"epc worktree check: epc lock refused the check `{self.probe()}`: "
                f"epc: cannot write {blocked / 'cache'}"
            ),
            line,
        )
        self.assertTrue(
            line.endswith(
                f"; {head[:12]} of feat/x in plain stays unchecked; run `epc worktree check "
                "feat/x` again"
            ),
            line,
        )
        self.assertNotIn("land a fix", line)
        self.assertEqual(
            self.branch_config("branch.feat/x.epc-checked", self.ws / "main" / "plain"), ""
        )
        self.assertEqual(records(self.record), [])


class MergeTurnTest(TurnCase):
    def merged(self, feature: Path, name: str) -> str:
        """feat/x's head."""
        self.commit(feature)
        head = self.head("HEAD", feature)
        self.push_commit(name)
        return head

    def test_epc_worktree_merge_runs_its_check_in_a_turn(self) -> None:
        feature = self.plain(check=self.probe())[0]
        head = self.merged(feature, "plain")
        result = self.epc("worktree", "merge", "feat/x", cwd=self.ws)
        self.assertIn("epc: running the check ", result.stdout)
        self.assertEqual(git("rev-parse", "HEAD~", cwd=feature), head)
        self.in_turn()

    def test_epc_worktree_merge_shows_the_launchers_waiting_line_while_it_waits_in_a_repo_whose_hook_runs_the_check(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.set_check(feature, self.probe())
        head = self.merged(feature, "app")
        status, out, err = self.waits(self.epc_argv("worktree", "merge", "feat/x"), ws)
        self.assertEqual(status, 0, out + err)
        self.assertEqual(git("rev-parse", "HEAD~", cwd=feature), head)
        self.in_turn()


class TaskFinishTurnTest(TurnCase):
    def test_epc_task_finish_in_a_repo_whose_hook_leaves_the_check_out_runs_its_check_in_a_turn(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        out = self.finish("plain#1.1").stdout
        self.assertIn(f"epc: running the check `{self.probe()}` in {checkout}", out)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.in_turn()

    def test_epc_task_finish_in_a_repo_whose_hook_runs_the_check_runs_its_commit_in_a_turn_and_the_check_once(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        head = self.head("HEAD", feature)
        out = self.finish("app#1.1").stdout
        self.assertNotIn("epc: running the check", out)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.in_turn()

    def test_epc_task_finish_shows_the_launchers_waiting_line_while_it_waits_in_a_repo_whose_hook_runs_the_check(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        head = self.head("HEAD", feature)
        status, out, err = self.waits(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE), self.ws
        )
        self.assertEqual(status, 0, out + err)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.in_turn()

    def test_a_landing_shows_its_commits_output_on_failure_alone(self) -> None:
        flag = self.dir / "passes"
        feature, checkout = self.hooked(
            f"echo said-on-stdout; echo said-on-stderr >&2; test -e {shlex.quote(str(flag))}"
        )
        head = self.head("HEAD", feature)
        failed = self.finish("app#1.1", ok=False)
        self.assertIn("said-on-stdout", failed.stderr)
        self.assertIn("said-on-stderr", failed.stderr)
        self.assertNotIn("said-on", failed.stdout)
        self.unchanged(feature, checkout, "app#1.1", head, failed.stderr)
        flag.touch()
        landed = self.finish("app#1.1")
        self.assertNotIn("said-on", landed.stdout + landed.stderr)
        self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_landing_prints_its_git_c_checkout_commit_line_in_a_repo_whose_hook_runs_the_check(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        out = self.finish("app#1.1").stdout.splitlines()
        primary, commit = self.ws / "main" / "app", self.head("HEAD", feature)
        self.assertEqual(
            [line for line in out if line.startswith("git ")],
            [
                f"git -C {checkout} switch -q --detach feat/x",
                f"git -C {checkout} merge -q --squash task/feat/x/app-1.1",
                f"git -C {checkout} commit -q -m '{MESSAGE}' -m 'Task: app#1.1'",
                f"git -C {feature} push -q origin {commit}:refs/heads/feat/x",
                f"git -C {feature} merge -q --ff-only {commit}",
                f"git -C {primary} worktree remove {checkout}",
                f"git -C {primary} branch -q -D task/feat/x/app-1.1",
            ],
        )

    def test_a_landing_in_a_checkout_holding_no_check_passes_while_another_turn_is_held(
        self,
    ) -> None:
        feature, checkout = self.plain()
        head = self.head("HEAD", feature)
        self.hold()
        result = self.finish("plain#1.1")
        self.assertNotIn(WAITING, result.stderr)
        self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_landing_whose_check_fails_refuses_keeping_the_feature_branch_and_frees_the_turn(
        self,
    ) -> None:
        feature, checkout = self.plain(check="exit 3")
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", ok=False).stderr
        self.assertTrue(
            stderr.startswith(
                "epc task finish: the check `exit 3` failed (exit 3); feat/x stays at "
            ),
            stderr,
        )
        self.unchanged(feature, checkout, "plain#1.1", head, stderr)
        self.free()

    def test_a_landing_whose_check_exits_75_refuses_as_a_failed_check_exit_status_1_in_its_line(
        self,
    ) -> None:
        feature, checkout = self.plain(check="exit 75")
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", ok=False).stderr
        self.assertTrue(
            stderr.startswith(
                "epc task finish: the check `exit 75` failed (exit 1); feat/x stays at "
            ),
            stderr,
        )
        self.unchanged(feature, checkout, "plain#1.1", head, stderr)

    def test_a_landing_the_lock_refuses_keeps_the_feature_branch_prints_the_launchers_line_and_names_the_lock_apart_from_a_failed_check(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        stderr = self.finish(
            "plain#1.1", ok=False, env=dict(self.env, EPICYCLE_CACHE=str(blocked / "cache"))
        ).stderr
        line = f"epc: cannot write {blocked / 'cache'}"
        self.assertTrue(
            stderr.startswith(
                f"epc task finish: epc lock refused the check `{self.probe()}`: {line}"
            ),
            stderr,
        )
        self.assertIn(f"; allow writes to {blocked / 'cache' / 'lock'}", stderr)
        self.assertEqual(stderr.count(line), 1, stderr)
        self.assertNotIn("failed (exit", stderr)
        self.finish_refused(feature, checkout, "plain#1.1", head, stderr)
        self.assertEqual(records(self.record), [])

    def test_a_landing_the_lock_refuses_keeps_the_feature_branch_and_names_the_rerun_alone(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        stderr = self.finish(
            "plain#1.1", ok=False, env=dict(self.env, EPICYCLE_CACHE=str(blocked / "cache"))
        ).stderr
        (line,) = stderr.splitlines()
        self.assertTrue(
            line.startswith(
                f"epc task finish: epc lock refused the check `{self.probe()}`: "
                f"epc: cannot write {blocked / 'cache'}"
            ),
            line,
        )
        self.assertTrue(
            line.endswith(
                f"; allow writes to {blocked / 'cache' / 'lock'}; feat/x stays at {head[:12]}; "
                "run `epc task finish plain#1.1 feat/x -m <message>` again"
            ),
            line,
        )
        self.kept(feature, checkout, "plain#1.1", head)

    def test_epc_task_finish_ended_while_it_waits_its_turn_leaves_no_epc_lock_behind_and_commits_nothing(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        head, start = self.head("HEAD", feature), self.head("HEAD", checkout)
        release = self.hold()
        holder = self.processes[-1]
        process, out, err = self.start(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        process.terminate()
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        self.assertNotIn("Traceback", err.read_text())
        release.touch()
        self.assertEqual(holder.wait(timeout=TIMEOUT), 0)
        self.free()
        self.assertEqual(records(self.record), [])
        self.kept(feature, checkout, "app#1.1", head)
        self.assertEqual(self.head("HEAD", checkout), start)
        self.assertEqual(git("log", "-g", "--format=%s", "HEAD", cwd=checkout).count(MESSAGE), 0)

    def test_epc_task_finish_ended_while_its_hooked_commits_check_holds_the_turn_ends_the_commit_before_another_take_gets_the_turn_and_lands_nothing(
        self,
    ) -> None:
        check, started = self.running()
        feature, checkout = self.hooked(check)
        head, start = self.head("HEAD", feature), self.head("HEAD", checkout)
        pid = self.ended_while_running(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE), self.ws, started
        )
        self.ended_before_the_next_take(pid)
        self.kept(feature, checkout, "app#1.1", head)
        self.assertEqual(self.head("HEAD", checkout), start)
        self.assertEqual(git("log", "-g", "--format=%s", "HEAD", cwd=checkout).count(MESSAGE), 0)

    def test_epc_task_finish_ended_while_its_checks_shell_runs_a_child_ends_the_child_and_leaves_the_task_worktree_clean(
        self,
    ) -> None:
        late = "late.txt"
        check, started = self.running(late)
        feature, checkout = self.plain(check=check)
        head = self.head("HEAD", feature)
        pid = self.ended_while_running(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), self.ws, started
        )
        self.ended_before_the_next_take(pid)
        self.releases[-1].touch()
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertFalse((checkout / late).exists())

    def test_under_an_epc_holding_no_lock_a_landing_refuses_naming_pipx_upgrade_epicycle(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        head = self.head("HEAD", feature)
        older = self.dir / "older"
        older.mkdir()
        (older / "epc").write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B {shlex.quote(str(EPC))} "$@"\n'
        )
        (older / "epc").chmod(0o755)
        env = dict(self.env, PATH=os.pathsep.join((str(older), self.env["PATH"])))
        stderr = self.finish("app#1.1", ok=False, env=env).stderr
        self.assertTrue(
            stderr.startswith(
                "epc task finish: epc lock refused the commit: epc lock: the installed epc "
                "holds no check lock; run `pipx upgrade epicycle`; feat/x stays at "
            ),
            stderr,
        )
        self.finish_refused(feature, checkout, "app#1.1", head, stderr)
        self.assertEqual(records(self.record), [])

    def test_where_epc_is_missing_from_path_a_landing_refuses_naming_pipx_install_epicycle(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        env = dict(self.env, PATH=restricted_path(self.dir / "tools"))
        stderr = self.finish("plain#1.1", ok=False, env=env).stderr
        self.assertTrue(
            stderr.startswith(
                "epc task finish: epc is missing from PATH; run `pipx install "
                "epicycle`; feat/x stays at "
            ),
            stderr,
        )
        self.finish_refused(feature, checkout, "plain#1.1", head, stderr)
        self.assertEqual(records(self.record), [])

    def test_a_process_a_check_leaves_running_holds_no_landing(self) -> None:
        started, release = self.dir / "left-started", self.dir / "left-release"
        left = shlex.join([sys.executable, "-B", "-c", RUNNING, str(started), str(release)])
        feature, checkout = self.plain(check=f"{left} >/dev/null & echo started")
        head = self.head("HEAD", feature)
        begun = time.monotonic()
        self.finish("plain#1.1")
        self.assertLess(time.monotonic() - begun, TIMEOUT / 2)
        self.until(started.exists, "the process the check left running")
        self.addCleanup(self.end, int(started.read_text()))
        self.assertFalse(release.exists())
        self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_refusals_line_prints_once_where_the_launcher_exits_long_after_writing_it(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        slow = self.dir / "slow"
        slow.mkdir()
        line = "epc: cannot lock the check turn"
        (slow / "epc").write_text(
            f'#!/bin/sh\nif [ "$1" = lock ]; then echo "{line}" >&2; sleep 1; exit 75; fi\n'
            f'exec {shlex.quote(str(KIT_BIN / "epc"))} "$@"\n'
        )
        (slow / "epc").chmod(0o755)
        env = dict(self.env, PATH=os.pathsep.join((str(slow), self.env["PATH"])))
        stderr = self.finish("plain#1.1", ok=False, env=env).stderr
        self.assertEqual(stderr.count(line), 1, stderr)
        self.assertIn(
            f"epc task finish: epc lock refused the check `{self.probe()}`: its line above; feat/x stays at ",
            stderr,
        )
        self.finish_refused(feature, checkout, "plain#1.1", head, stderr)
        self.assertEqual(records(self.record), [])

    def test_epc_task_finish_run_inside_a_turn_runs_its_check_inside_that_turn(self) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        marker = self.dir / "marker"
        argv = [
            KIT_BIN / "epc",
            "lock",
            "--",
            "sh",
            "-c",
            'printf %s "$EPICYCLE_TURN" >"$1"; shift; exec "$@"',
            "sh",
            marker,
            *self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
        ]
        result = subprocess.run(
            [str(a) for a in argv],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(WAITING, result.stderr)
        self.assertEqual(self.head("HEAD~", feature), head)
        (found,) = records(self.record)
        self.assertTrue(found["held"])
        self.assertEqual(found["marker"], marker.read_text())


class CheckTurnTest(TurnCase):
    def test_epc_check_ended_while_its_check_holds_the_turn_ends_the_check_before_another_take_gets_the_turn(
        self,
    ) -> None:
        check, started = self.running()
        checkout = self.plain(check=check)[1]
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started)
        self.ended_before_the_next_take(pid)

    def test_epc_check_interrupted_while_its_check_holds_the_turn_ends_the_check_before_another_take_gets_the_turn(
        self,
    ) -> None:
        check, started = self.running()
        checkout = self.plain(check=check)[1]
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started, signal.SIGINT)
        self.ended_before_the_next_take(pid)

    def test_epc_check_ended_while_its_check_forks_a_stream_of_processes_ends_each_before_another_take_gets_the_turn(
        self,
    ) -> None:
        started, head = self.dir / "stream-started", str(self.dir / "stre")
        check = (
            f"touch {shlex.quote(str(started))}; tag={shlex.quote(head)}am; "
            "while :; do sh -c 'sleep 30; :' \"$tag\" & sleep 0.01; done"
        )
        checkout = self.plain(check=check)[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout)
        self.until(started.exists, "the running check")
        self.until(lambda: self.tagged(head) > 1, "the check's processes")
        process.terminate()
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        result = subprocess.run(
            [str(KIT_BIN / "epc"), "lock", "--", sys.executable, "-B", "-c", TAGGED, head, "am"],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "0\n", ""))

    def test_a_process_a_check_leaves_in_a_session_of_its_own_holding_the_turns_descriptor_holds_no_turn_once_epc_check_is_ended(
        self,
    ) -> None:
        left, started, release = (
            self.dir / "daemon-left",
            self.dir / "daemon-started",
            self.dir / "daemon-release",
        )
        self.releases.append(release)
        checkout = self.plain(
            check=shlex.join(
                [sys.executable, "-B", "-c", DAEMON, str(left), str(started), str(release)]
            )
        )[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout)
        self.until(started.exists, "the running check")
        daemon = int(left.read_text())
        self.addCleanup(self.end, daemon)
        process.terminate()
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        self.assertFalse(self.gone(daemon))
        self.free()

    def killed_with_its_group(self, signum: int) -> None:
        check, started = self.running()
        checkout = self.plain(check=check)[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout, group=True)
        self.until(started.exists, "the running check")
        os.killpg(process.pid, signum)
        self.assertEqual(process.wait(timeout=TIMEOUT), -signum, out.read_text() + err.read_text())
        self.ended_before_the_next_take(int(started.read_text()))

    def test_epc_check_killed_with_its_process_group_by_sigkill_leaves_no_check_running_when_the_next_take_gets_the_turn(
        self,
    ) -> None:
        self.killed_with_its_group(signal.SIGKILL)

    def test_epc_check_sent_sigquit_with_its_process_group_leaves_no_check_running_when_the_next_take_gets_the_turn(
        self,
    ) -> None:
        self.killed_with_its_group(signal.SIGQUIT)

    def test_a_group_kill_of_the_caller_leaves_no_job_of_a_checks_own_session_running_beside_the_next_turn(
        self,
    ) -> None:
        started, release = self.dir / "job-started", self.dir / "job-release"
        self.releases.append(release)
        ws, feature = self.feature()
        self.set_check(
            feature,
            shlex.join(
                [sys.executable, "-B", "-c", JOB, str(ROOT / "lib"), str(started), str(release)]
            ),
        )
        run = "import sys; from epicycle import check; sys.exit(check.run())"
        env = dict(self.env, PYTHONPATH=str(ROOT / "lib"))
        process, out, err = self.start(
            [KIT_BIN / "epc", "lock", "--", sys.executable, "-B", "-c", run],
            cwd=feature,
            env=env,
            group=True,
        )
        self.until(started.exists, "the job")
        self.addCleanup(self.end, int(started.read_text()))
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=TIMEOUT)
        pid = int(started.read_text())
        next_take, next_out, next_err = self.start(
            [KIT_BIN / "epc", "lock", "--", sys.executable, "-B", "-c", ENDED, pid]
        )
        self.until(
            lambda: (
                WAITING in next_err.read_text()
                or "waiting for another check" in next_err.read_text()
            ),
            "the next take's waiting line",
        )
        self.assertIsNone(next_take.poll())
        release.touch()
        self.assertEqual(next_take.wait(timeout=TIMEOUT), 0, next_err.read_text())
        self.assertEqual(next_out.read_text(), "ended\n")

    def test_the_check_runs_in_epcs_process_group(self) -> None:
        group = self.dir / "group"
        write = "import os, sys; open(sys.argv[1], 'w').write(str(os.getpgrp()))"
        check = shlex.join([sys.executable, "-B", "-c", write, str(group)])
        checkout = self.plain(check=check)[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout, group=True)
        self.assertEqual(process.wait(timeout=TIMEOUT), 0, out.read_text() + err.read_text())
        self.assertEqual(group.read_text(), str(process.pid))

    def test_a_check_that_pipes_an_endless_writer_into_head_n_1_finishes_in_the_turn(self) -> None:
        checkout = self.plain(
            check=f"while :; do echo y; done | head -n 1 >/dev/null; {self.probe()}"
        )[1]
        result = subprocess.run(
            [str(a) for a in self.epc_argv("check")],
            cwd=checkout,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.in_turn()

    def test_a_checks_own_exit_status_75_makes_epc_check_exit_1(self) -> None:
        checkout = self.plain(check="exit 75")[1]
        result = subprocess.run(
            [str(a) for a in self.epc_argv("check")],
            cwd=checkout,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(
            (result.returncode, result.stderr),
            (1, "epc check: the check `exit 75` failed (exit 1)\n"),
        )

    def script(self, name: str, script: str, *args: object) -> tuple[str, Path]:
        """(the command, its started file)."""
        started, release = self.dir / f"{name}-started", self.dir / f"{name}-release"
        self.releases.append(release)
        return shlex.join(
            [sys.executable, "-B", "-c", script, str(started), *map(str, args), str(release)]
        ), started

    def test_epc_check_ended_while_its_check_ignores_termination_kills_the_check_within_the_grace_period(
        self,
    ) -> None:
        check, started = self.script("ignoring", IGNORING)
        checkout = self.plain(check=check + "; true")[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout)
        self.until(started.exists, "the running check")
        begun = time.monotonic()
        process.terminate()
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        self.assertLess(time.monotonic() - begun, 20)
        self.ended_before_the_next_take(int(started.read_text()))

    def test_a_second_termination_of_epc_check_kills_its_check_at_once(self) -> None:
        check, started = self.script("ignoring", IGNORING)
        checkout = self.plain(check=check + "; true")[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout)
        self.until(started.exists, "the running check")
        process.terminate()
        time.sleep(2.2)
        self.assertIsNone(process.poll())
        begun = time.monotonic()
        process.terminate()
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        self.assertLess(time.monotonic() - begun, 5)
        self.ended_before_the_next_take(int(started.read_text()))

    def cleaned_up_when_its_group_is_signalled(self, signum: int) -> None:
        log = self.dir / "group-cleanup-log"
        check, started = self.script("group-cleanup", CLEANUP, log, 1)
        checkout = self.plain(check=check)[1]
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout, group=True)
        self.until(started.exists, "the running check")
        os.killpg(process.pid, signum)
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signum, out.read_text() + err.read_text()
        )
        self.ended_before_the_next_take(int(started.read_text()))
        self.assertEqual(log.read_text().splitlines()[-1], "exit")

    def test_a_termination_sent_to_epcs_process_group_lets_the_checks_cleanup_run_to_its_end(
        self,
    ) -> None:
        self.cleaned_up_when_its_group_is_signalled(signal.SIGTERM)

    def test_a_hangup_sent_to_epcs_process_group_lets_the_checks_cleanup_run_to_its_end(
        self,
    ) -> None:
        self.cleaned_up_when_its_group_is_signalled(signal.SIGHUP)

    def test_epc_check_ended_while_its_check_cleans_up_on_termination_runs_the_cleanup_once(
        self,
    ) -> None:
        log = self.dir / "cleanup-log"
        check, started = self.script("cleanup", CLEANUP, log, 1)
        checkout = self.plain(check=check)[1]
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started)
        self.ended_before_the_next_take(pid)
        self.assertEqual(log.read_text(), "TERM\nexit\n")

    def test_epc_check_ended_while_its_checks_child_outlives_its_parent_ends_the_child_before_another_take_gets_the_turn(
        self,
    ) -> None:
        log = self.dir / "outliving-log"
        check, started = self.script("outliving", CLEANUP, log, 2)
        checkout = self.plain(check=check + "; true")[1]
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started)
        self.ended_before_the_next_take(pid)
        self.assertEqual(log.read_text(), "TERM\nexit\n")

    def tagged(self, head: str) -> int:
        return int(
            subprocess.run(
                [sys.executable, "-B", "-c", TAGGED, head, "am"],
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            ).stdout
        )


class HostTurnTest(HostCase):
    BOT = "agents[bot] <4100+agents[bot]@users.noreply.github.com>"
    SSH = "git@github.com:owner/repo.git"

    def setUp(self) -> None:
        super().setUp()
        self.record = self.ws / ".scratch" / "record"
        self.record.parent.mkdir()
        (self.ws / ".scratch" / "probe.py").write_text(PROBE)
        self.check = Path(self.host.env()["XDG_CACHE_HOME"]) / "epicycle" / "lock" / "check"
        self.probe = shlex.join(
            [
                sys.executable,
                "-B",
                str(self.ws / ".scratch" / "probe.py"),
                str(self.record),
                str(self.check),
            ]
        )
        self.git_env = {}

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return super().epc(*args, ok=ok, env={**self.git_env, **(env or {})})

    def finish(self) -> subprocess.CompletedProcess[str]:
        return self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")

    def in_turn(self) -> None:
        (found,) = records(self.record)
        self.assertTrue(found["held"])
        self.assertTrue(
            found["marker"].endswith(f":{os.path.realpath(self.check)}"), found["marker"]
        )

    def test_a_landing_in_a_fixture_built_on_the_host_stubs_environment_runs_tests_bin_epc_lock(
        self,
    ) -> None:
        self.workspace("repo")
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["repo"]["check"] = self.probe
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.feature_issue()
        self.task()
        self.assertIn(f"epc: running the check `{self.probe}`", self.finish().stdout)
        self.in_turn()

    def test_a_landings_commit_run_in_a_turn_keeps_its_author(self) -> None:
        self.workspace("repo")
        primary, remote = self.ws / "main" / "repo", self.ws / ".remotes" / "repo.git"
        host_git("remote", "set-url", "origin", self.SSH, cwd=primary)
        self.host.git_remote(REPO, remote)
        entries = [
            (f"url.{remote}.insteadOf", self.SSH),
            ("http.proxy", self.host.url),
            (f"http.{self.host.url}/.proxy", ""),
        ]
        self.git_env = {
            "EPICYCLE_GITHUB_GIT": self.host.git_url,
            "GIT_CONFIG_COUNT": str(len(entries)),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        for index, (key, value) in enumerate(entries):
            self.git_env.update(
                {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
            )
        self.feature_issue()
        keys = Path(tempfile.mkdtemp(dir=self.ws / ".scratch"))
        subprocess.run(
            ["openssl", "genrsa", "-out", str(keys / "app.pem"), "2048"],
            check=True,
            capture_output=True,
        )
        folder = Path(self.host.env()["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(keys / "app.pem", folder / "app.pem")
        (folder / "app.pem").chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(folder / "app.pem")}))
        self.host.app(installed=[REPO])
        hooks.write_shims(primary)
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        feature = self.ws / "feat-x" / "repo"
        (feature / "epicycle.json").write_text(json.dumps({"check": self.probe}))
        host_git("add", "epicycle.json", cwd=feature)
        host_git(
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: add the check", cwd=feature
        )
        self.epc("task", "start", "repo#18.1", "feat/x")
        checkout = self.ws / ".tasks" / "feat-x" / "repo-18.1" / "repo"
        (checkout / "work.txt").write_text("work\n")
        host_git("add", "work.txt", cwd=checkout)
        host_git(
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: add the work", cwd=checkout
        )
        out = self.finish().stdout
        self.assertNotIn("epc: running the check", out)
        self.in_turn()
        self.assertEqual(
            host_git("log", "-1", "--format=%an <%ae>", "feat/x", cwd=primary), self.BOT
        )
        self.assertEqual(
            host_git("log", "-1", "--format=%cn <%ce>", "feat/x", cwd=primary),
            f"{HOST_ENV['GIT_COMMITTER_NAME']} <{HOST_ENV['GIT_COMMITTER_EMAIL']}>",
        )


class ProcessTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.proc = self.dir / "proc"
        self.proc.mkdir()
        self.stat(os.getpid(), 1, start=1)
        self.namespace = {}
        exec(worktree.MAP.split("def send")[0], self.namespace)

    def stat(
        self, pid: int, ppid: int, state: str = "S", start: int = 100, name: str = "(a b) c)"
    ) -> None:
        folder = self.proc / str(pid)
        folder.mkdir()
        fields = [state, str(ppid)] + ["0"] * 17 + [str(start)] + ["0"] * 10
        (folder / "stat").write_text(f"{pid} {name} {' '.join(fields)}\n")

    def tree(self, roots: dict[int, str] | None = None, proc: Path | None = None) -> dict[int, str]:
        self.namespace["PROC"] = str(proc or self.proc)
        return self.namespace["tree"](roots or {})

    def test_a_tree_from_a_proc_folder_holds_each_descendant_of_its_roots_and_no_zombie(
        self,
    ) -> None:
        me = os.getpid()
        self.stat(5001, me)
        self.stat(5002, 5001, start=7)
        self.stat(5003, me, state="Z")
        self.stat(5004, 5003)
        self.stat(5005, 4999, start=9)
        (self.proc / "self").mkdir()
        (self.proc / "5006").mkdir()
        self.assertEqual(self.tree(), {5001: "100", 5002: "7"})
        self.assertEqual(self.tree({5005: "9"}), {5001: "100", 5002: "7", 5005: "9"})

    def test_a_tree_leaves_out_a_pid_whose_start_time_changed(self) -> None:
        self.stat(5005, 4999, start=9)
        self.stat(5006, 5005)
        self.assertEqual(self.tree({5005: "8"}), {})
        self.assertEqual(self.tree({5005: "9"}), {5005: "9", 5006: "100"})

    def fake_ps(self) -> None:
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        ps = bin_dir / "ps"
        ps.write_text(
            f"#!/bin/sh\necho '5001 {os.getpid()} S Mon Jan  1 00:00:00 2024'\n"
            "echo '5002 5001 Z Mon Jan  1 00:00:00 2024'\n"
        )
        ps.chmod(0o755)
        saved = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", saved)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{saved}"

    def test_a_tree_reads_ps_where_the_proc_folder_is_missing(self) -> None:
        self.fake_ps()
        self.assertEqual(self.tree(proc=self.dir / "missing"), {5001: "Mon Jan 1 00:00:00 2024"})

    def test_a_tree_reads_ps_where_the_proc_folder_holds_no_entry_for_its_own_process(self) -> None:
        self.stat(5003, os.getpid())
        (self.proc / str(os.getpid()) / "stat").unlink()
        self.fake_ps()
        self.assertEqual(self.tree(), {5001: "Mon Jan 1 00:00:00 2024"})


class SignalPassingTest(unittest.TestCase):
    def test_a_termination_arriving_while_the_first_is_handled_counts_as_the_first(self) -> None:
        namespace = {}
        exec(worktree.MAP.split("for signum, handler")[0], namespace)
        ended, sent, nested = [], [], []

        class Clock:
            def monotonic(self) -> float:
                if not nested:
                    nested.append(True)
                    namespace["pass_on"](signal.SIGTERM, None)
                return 100.0

        class Child:
            def send_signal(self, signum: int) -> None:
                sent.append(signum)

        namespace.update(time=Clock(), child=Child(), end=ended.append)
        namespace["pass_on"](signal.SIGTERM, None)
        self.assertEqual(ended, [signal.SIGTERM])
        self.assertEqual(sent, [signal.SIGTERM])
        self.assertEqual(namespace["killing"], [])


if __name__ == "__main__":
    unittest.main()
