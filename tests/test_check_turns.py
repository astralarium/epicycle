"""The checks `epc` runs in the machine's check turn (lib/epicycle/turn.py)."""

from __future__ import annotations

import contextlib
import errno
import io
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
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cases import ENDED
from cases import MESSAGE
from cases import PAUSE
from cases import RUNNING
from cases import TurnCase
from hoststub import HostStub
from kit import KIT_BIN
from kit import ROOT
from kit import TIMEOUT
from kit import WAITING
from kit import git
from kit import records
from kit import restricted_path

from epicycle import feature as features
from epicycle import turn

# `IGNORING <started> <release>`: ignores a termination, writes its pid to started,
# then waits for release.
IGNORING = r"""
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1] + ".part", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".part", sys.argv[1])
while not os.path.exists(sys.argv[2]):
    if not os.path.isdir(os.path.dirname(sys.argv[2])):
        sys.exit(1)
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
    if not os.path.isdir(os.path.dirname(sys.argv[4])):
        sys.exit(1)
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
    if not os.path.isdir(os.path.dirname(sys.argv[3])):
        sys.exit(1)
    time.sleep(0.02)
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
wait = '''import os, sys, time
while not os.path.exists(sys.argv[2]):
    if not os.path.isdir(os.path.dirname(sys.argv[2])):
        sys.exit(1)
    time.sleep(0.02)
'''
write = '''import os, sys
with open(sys.argv[1] + ".part", "w") as f:
    f.write(str(os.getpid()))
os.replace(sys.argv[1] + ".part", sys.argv[1])
'''
subprocess.Popen([sys.executable, "-c", write + wait, sys.argv[2], sys.argv[3]], start_new_session=True,
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 pass_fds=lock.turn_fds())
time.sleep(60)
"""

# `KILL_STEPS <holder>`: kills with SIGKILL the process of a merge's steps.
# That is the grandchild, on the way to this process, of the launcher holder names,
# which starts the process that ends the steps' tree.
# Reads /proc where it exists, else ps.
KILL_STEPS = r"""
import os, signal, subprocess, sys

def parent(pid):
    if os.path.isdir("/proc/self"):
        with open(f"/proc/{pid}/stat") as stat:
            data = stat.read()
        return int(data[data.rindex(")") + 2:].split()[1])
    return int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout)

with open(sys.argv[1]) as holder:
    launcher = int(holder.read().split()[-1])
chain = [os.getpid()]
while chain[-1] != launcher:
    chain.append(parent(chain[-1]))
os.kill(chain[-3], signal.SIGKILL)
"""

# A check that writes to stderr more than a pipe holds, its first line FLOOD.
FLOOD = "printf 'FL%s\\n' OOD >&2; yes | head -c 300000 >&2"


# A commit hook that stages a file of its own.
STAGE_HOOKED = "echo hooked >hooked.txt && git add hooked.txt"

# More than all the pipes between a check and its reader hold, and a passing check that writes it.
FLOODED = b"0123456789\n" * 100000
FLOODING = f"yes 0123456789 | head -c {len(FLOODED)} >&2"


class FullDisk(io.RawIOBase):
    """A file whose every write fails."""

    def writable(self) -> bool:
        return True

    def write(self, data: object) -> int:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


class RelayTest(unittest.TestCase):
    def test_a_relay_whose_writes_fail_reads_its_pipe_to_the_end(self) -> None:
        program = "import sys; sys.stderr.write('a line\\n' * 50000 + 'the last\\n')"
        with subprocess.Popen([sys.executable, "-c", program], stderr=subprocess.PIPE) as process:
            assert process.stderr is not None
            self.addCleanup(process.kill)
            relay = turn.Relay(process.stderr, FullDisk(), hold=0)
            relay.run()
            self.assertEqual(process.wait(timeout=20), 0)
        relay.end()
        relay.write_out()
        self.assertEqual(relay.last.strip(), b"the last")


class MergeAndFinishCase(TurnCase):
    def reading(self) -> str:
        """A command that logs the kind and base it reads; its caller's environment holds others."""
        self.env.update(EPICYCLE_CHECK_KIND="stale", EPICYCLE_CHECK_BASE="stale")
        log = shlex.quote(str(self.dir / "read"))
        return f'echo "$EPICYCLE_CHECK_KIND $EPICYCLE_CHECK_BASE" >>{log}'

    def read(self) -> list[str]:
        return (self.dir / "read").read_text().splitlines()

    def blocking(self, record: str = "true") -> tuple[str, Path, Path]:
        """(a command whose first run writes record and waits for the release,
        the file it then makes, the release)."""
        flag, started, release = self.dir / "first", self.dir / "blocked", self.dir / "unblock"
        self.releases.append(release)
        q = shlex.quote
        return (
            f"{record} && if mkdir {q(str(flag))} 2>/dev/null; then touch {q(str(started))}; "
            f"while [ ! -e {q(str(release))} ]; do [ -d {q(str(self.dir))} ] || exit 1; "
            "sleep 0.02; done; fi",
            started,
            release,
        )

    def queued(self, *argvs: Sequence[object], cwd: Path | None = None) -> list[tuple[int, str]]:
        """Starts each argv in cwd while another command holds the turn.
        Once each waits, releases the turn.
        Returns (exit status, stdout and stderr) of each."""
        release = self.hold()
        started = []
        for argv in argvs:
            process, out, err = self.start(argv, cwd=cwd or self.ws)
            self.until(lambda: WAITING in err.read_text(), "the waiting line")
            started.append((process, out, err))
        release.touch()
        return [
            (process.wait(timeout=TIMEOUT), out.read_text() + err.read_text())
            for process, out, err in started
        ]


class FeatureCheckTurnTest(MergeAndFinishCase):
    def checked_merge(self) -> Path:
        """The feature worktree."""
        self.epc("clone", self.remote("plain", own_config=False), "--dir", "ws", cwd=self.outside)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = {"task": "true", "feature": self.probe()}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("feature", "start", "feat/x", cwd=self.ws)
        self.commit(self.ws / "feat/x" / "plain")
        return self.ws / "feat/x" / "plain"

    def test_epc_feature_check_runs_check_feature_in_a_turn_after_a_turn_another_command_holds(
        self,
    ) -> None:
        self.checked_merge()
        status, out, err = self.waits(self.epc_argv("feature", "check", "feat/x"), self.ws)
        self.assertEqual(status, 0, out + err)
        self.in_turn()

    def test_epc_feature_check_hands_check_feature_its_kind_and_the_base_of_its_feature(
        self,
    ) -> None:
        feature = self.checked_merge()
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = {"feature": self.reading()}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        base = self.head("HEAD~", feature)
        self.epc("feature", "check", "feat/x", cwd=self.ws)
        self.assertEqual(self.read(), [f"feature {base}"])

    def test_a_feature_check_whose_feature_moves_while_it_waits_records_the_head_it_ran_on(
        self,
    ) -> None:
        feature = self.checked_merge()
        release = self.hold()
        process, out, err = self.start(self.epc_argv("feature", "check", "feat/x"), cwd=self.ws)
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        self.commit(feature, "moved.txt")
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 0, out.read_text() + err.read_text())
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleChecked", self.ws / "main" / "plain"),
            self.head("HEAD", feature),
        )

    def test_a_feature_check_whose_worktree_changes_while_it_waits_refuses_and_records_nothing(
        self,
    ) -> None:
        feature = self.checked_merge()
        release = self.hold()
        process, out, err = self.start(self.epc_argv("feature", "check", "feat/x"), cwd=self.ws)
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        (feature / "loose.txt").write_text("loose\n")
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        self.assertIn(f"{feature} has uncommitted changes", err.read_text())
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleChecked", self.ws / "main" / "plain"), ""
        )

    def test_a_refusal_by_the_lock_in_epc_feature_check_leaves_the_head_unchecked_and_names_its_rerun(
        self,
    ) -> None:
        feature = self.checked_merge()
        head = self.head("HEAD", feature)
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        result = subprocess.run(
            [str(a) for a in self.epc_argv("feature", "check", "feat/x")],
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
                "epc feature check: epc lock refused the check turn: "
                f"epc: cannot write {blocked / 'cache'}"
            ),
            line,
        )
        self.assertTrue(
            line.endswith(
                f"; {head[:12]} of feat/x in plain stays unchecked; run `epc feature check "
                "feat/x` again"
            ),
            line,
        )
        self.assertNotIn("finish a fix task", line)
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleChecked", self.ws / "main" / "plain"), ""
        )
        self.assertEqual(records(self.record), [])

    def test_a_feature_check_whose_steps_are_killed_leaves_the_head_unchecked_and_names_its_rerun(
        self,
    ) -> None:
        feature = self.checked_merge()
        script = self.dir / "kill-steps.py"
        script.write_text(KILL_STEPS)
        run = [sys.executable, "-B", str(script), str(self.check.with_name("holder"))]
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["check"] = {"feature": shlex.join(run)}
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        head = self.head("HEAD", feature)
        stderr = self.epc("feature", "check", "feat/x", cwd=self.ws, check=False).stderr
        self.assertTrue(
            stderr.endswith(
                f"; {head[:12]} of feat/x in plain stays unchecked; run `epc feature check "
                "feat/x` again\n"
            ),
            stderr,
        )
        self.assertEqual(
            self.branch_config("branch.feat/x.epicycleChecked", self.ws / "main" / "plain"), ""
        )
        self.free()


class MergeTurnTest(MergeAndFinishCase):
    def merged(self, feature: Path, name: str) -> str:
        """feat/x's head."""
        self.commit(feature)
        head = self.head("HEAD", feature)
        self.push_commit(name)
        return head

    def test_a_clean_base_merge_waits_its_turn_and_finishes_where_check_task_fails(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.set_check(feature, f"{self.probe()}; exit 3")
        head = self.merged(feature, "app")
        status, out, err = self.waits(self.epc_argv("feature", "merge", "feat/x"), ws)
        self.assertEqual(status, 0, out + err)
        self.assertEqual(git("rev-parse", "HEAD~", cwd=feature), head)
        self.assertEqual(records(self.record), [])

    def test_epc_feature_merge_of_a_feature_with_no_worktree_names_the_command_adding_it(
        self,
    ) -> None:
        feature = self.plain(check="true")[0]
        self.merged(feature, "plain")
        git("worktree", "remove", "--force", str(feature), cwd=self.ws / "main" / "plain")
        result = self.epc("feature", "merge", "feat/x", "--repo", "plain", cwd=self.ws, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(
            result.stderr.endswith("run `epc feature start feat/x --repo plain`\n"), result.stderr
        )

    def conflicting(self, feature: Path, name: str) -> str:
        """feat/x's head, main holding a change that conflicts with feat/x's."""
        self.commit(feature)
        head = self.head("HEAD", feature)
        self.push_commit(name, path="work.txt")
        return head

    def test_a_merge_waiting_behind_one_that_conflicts_refuses_naming_the_merge_under_way(
        self,
    ) -> None:
        feature = self.plain(check="true")[0]
        self.conflicting(feature, "plain")
        argv = self.epc_argv("feature", "merge", "feat/x")
        (first, one), (second, two) = self.queued(argv, argv)
        self.assertEqual((first, second), (1, 1), one + two)
        conflict, refusal = sorted((one, two), key=lambda text: "under way" in text)
        self.assertIn("conflicts in work.txt", conflict)
        self.assertIn("plain has task/feat/x/merge, a merge under way", refusal)

    def resolve(self, checkout: Path | None = None) -> None:
        """Commits the resolution of the conflicting merge in checkout, by default plain's."""
        checkout = checkout or self.ws / ".tasks" / "feat/x" / "merge" / "plain"
        (checkout / "work.txt").write_text("both\n")
        git("add", "-A", cwd=checkout)
        git("commit", "-q", "--no-edit", cwd=checkout)

    def test_an_abort_waits_for_the_continue_at_work_and_drops_only_a_merge_that_did_not_land(
        self,
    ) -> None:
        proceed = self.epc_argv("feature", "merge", "--continue", "feat/x")
        for passes, leftover in ((True, False), (True, True), (False, False)):
            with self.subTest(passes=passes, leftover=leftover):
                self.stop_all()
                self.setUp()
                check, started, release = self.blocking()
                failed = shlex.quote(str(self.dir / "failed"))
                once = f"[ -e {failed} ] || {{ touch {failed}; exit 1; }}"
                feature = self.plain(
                    check=check if passes else f"{check}; exit 3",
                    checkout={"teardown": once if leftover else "true"},
                )[0]
                head = self.conflicting(feature, "plain")
                self.epc("feature", "merge", "feat/x", cwd=self.ws, check=False)
                self.resolve()
                merge = self.ws / ".tasks" / "feat/x" / "merge"
                first, _, first_err = self.start(proceed, cwd=self.ws)
                self.until(started.exists, "the check")
                abort, out, err = self.start(
                    self.epc_argv("feature", "merge", "--abort", "feat/x"), cwd=self.ws
                )
                self.until(
                    lambda: "waiting for" in err.read_text() or abort.poll() is not None,
                    "the abort",
                )
                self.assertIsNone(abort.poll(), out.read_text())
                self.assertTrue((merge / "plain").is_dir())
                second, _, second_err = self.start(proceed, cwd=self.ws)
                self.assertEqual(second.wait(timeout=TIMEOUT), 1)
                self.assertTrue(
                    second_err.read_text().endswith(
                        "run `epc feature merge --continue feat/x` again\n"
                    ),
                    second_err.read_text(),
                )
                release.touch()
                self.assertEqual(
                    (first.wait(timeout=TIMEOUT), abort.wait(timeout=TIMEOUT)),
                    (0, 1) if passes and not leftover else (1, 0),
                    first_err.read_text() + err.read_text(),
                )
                self.assertFalse(merge.exists())
                self.assertEqual(self.head("HEAD^" if passes else "HEAD", feature), head)
                said = out.read_text() + err.read_text()
                self.assertEqual("the merge into feat/x has landed" in said, passes, said)
                self.assertEqual("dropped the merge into feat/x" in said, not passes, said)
                if passes:
                    self.assertEqual((feature / "work.txt").read_text(), "both\n")

    def test_an_abort_waits_for_a_new_merge_and_says_that_it_landed(self) -> None:
        for at in ("push", "teardown"):
            with self.subTest(at):
                self.stop_all()
                self.setUp()
                stop, started, release = self.blocking()
                feature = self.plain(
                    check="true", checkout={"teardown": stop if at == "teardown" else "true"}
                )[0]
                self.merged(feature, "plain")
                if at == "push":
                    hook = self.dir / "plain.git" / "hooks" / "pre-receive"
                    hook.write_text(f"#!/bin/sh\n{stop}\n")
                    hook.chmod(0o755)
                merging, _, merge_err = self.start(
                    self.epc_argv("feature", "merge", "feat/x"), cwd=self.ws
                )
                self.until(started.exists, f"the merge's {at}")
                abort, out, err = self.start(
                    self.epc_argv("feature", "merge", "--abort", "feat/x"), cwd=self.ws
                )
                self.until(
                    lambda: "waiting for" in err.read_text() or abort.poll() is not None,
                    "the abort",
                )
                self.assertIsNone(abort.poll(), out.read_text() + err.read_text())
                release.touch()
                self.assertEqual(merging.wait(timeout=TIMEOUT), 0, merge_err.read_text())
                self.assertEqual(abort.wait(timeout=TIMEOUT), 1, out.read_text())
                self.assertIn("the merge into feat/x has landed", err.read_text())
                self.assertFalse((self.ws / ".tasks" / "feat/x" / "merge").exists())

    def test_a_new_merge_is_refused_while_a_continue_removes_the_last_one(self) -> None:
        self.workspace("app", "lib")
        self.epc("feature", "start", "feat/x", "--repo", "app", cwd=self.ws)
        self.conflicting(self.ws / "feat/x" / "app", "app")
        again = ("feature", "merge", "feat/x", "--repo", "app")
        self.epc(*again, cwd=self.ws, check=False)
        merge = self.ws / ".tasks" / "feat/x" / "merge"
        self.resolve(merge / "app")
        teardown, started, release = self.blocking()
        first, _, first_err = self.start(
            self.epc_argv("feature", "merge", "--continue", "feat/x"),
            cwd=self.ws,
            env=dict(self.env, KIT_TEST_TEARDOWN=f'case "$PWD" in */merge/lib) {teardown};; esac'),
        )
        self.until(started.exists, "the peer's teardown")
        stderr = self.epc(*again, cwd=self.ws, check=False).stderr
        self.assertTrue(stderr.endswith(f"run `epc {shlex.join(again)}` again\n"), stderr)
        self.assertTrue((merge / "lib").is_dir())
        release.touch()
        self.assertEqual(first.wait(timeout=TIMEOUT), 0, first_err.read_text())
        self.assertFalse(merge.exists())

    def test_epc_feature_merge_continue_hands_its_check_the_features_head_as_its_base(
        self,
    ) -> None:
        feature = self.plain(check=self.reading())[0]
        head = self.conflicting(feature, "plain")
        self.epc("feature", "merge", "feat/x", cwd=self.ws, check=False)
        self.resolve()
        self.epc("feature", "merge", "--continue", "feat/x", cwd=self.ws)
        self.assertEqual(self.read(), [f"task {head}"])

    def test_epc_feature_merge_continue_checks_and_pushes_its_merge_inside_one_turn(
        self,
    ) -> None:
        feature = self.plain(check=self.probe())[0]
        self.conflicting(feature, "plain")
        self.epc("feature", "merge", "feat/x", cwd=self.ws, check=False)
        self.resolve()
        hook = self.dir / "plain.git" / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\n{self.probe()}\n")
        hook.chmod(0o755)
        self.epc("feature", "merge", "--continue", "feat/x", cwd=self.ws)
        checked, pushed = records(self.record)
        self.assertTrue(checked["held"] and pushed["held"])
        self.assertEqual(checked["marker"], pushed["marker"])

    def test_a_merge_the_lock_refuses_keeps_the_feature_and_names_its_rerun(self) -> None:
        feature = self.plain(check=self.probe())[0]
        head = self.merged(feature, "plain")
        blocked = self.dir / "blocked"
        blocked.write_text("a file\n")
        self.env["EPICYCLE_CACHE"] = str(blocked / "cache")
        stderr = self.epc("feature", "merge", "feat/x", cwd=self.ws, check=False).stderr
        self.assertTrue(
            stderr.endswith(
                f"; feat/x stays at {head[:12]}; run `epc feature merge feat/x --repo plain` "
                "again\n"
            ),
            stderr,
        )
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("status", "--porcelain", cwd=feature), "")
        self.assertFalse((self.ws / ".tasks" / "feat/x" / "merge").exists())

    def test_a_merge_whose_steps_are_killed_during_its_check_names_continue_and_abort(
        self,
    ) -> None:
        script = self.dir / "kill-steps.py"
        script.write_text(KILL_STEPS)
        run = [sys.executable, "-B", str(script), str(self.check.with_name("holder"))]
        feature = self.plain(check=shlex.join(run))[0]
        head = self.conflicting(feature, "plain")
        self.epc("feature", "merge", "feat/x", cwd=self.ws, check=False)
        self.resolve()
        stderr = self.epc(
            "feature", "merge", "--continue", "feat/x", cwd=self.ws, check=False
        ).stderr
        self.assertTrue(
            stderr.endswith(
                f"; feat/x is at {head[:12]}; run `epc feature merge --continue feat/x`, or "
                "`epc feature merge --abort feat/x`\n"
            ),
            stderr,
        )
        self.epc("feature", "merge", "--abort", "feat/x", cwd=self.ws)
        self.assertEqual(self.head("HEAD", feature), head)
        self.free()

    def test_epc_feature_merge_pushes_a_merge_held_unpushed_beside_a_dirty_feature_worktree(
        self,
    ) -> None:
        feature = self.plain(check="true")[0]
        self.merged(feature, "plain")
        self.epc("feature", "merge", "feat/x", cwd=self.ws)
        head = self.head("HEAD", feature)
        remote = self.dir / "plain.git"
        git("update-ref", "-d", "refs/heads/feat/x", cwd=remote)
        (feature / "work.txt").write_text("edited\n")
        self.epc("feature", "merge", "feat/x", cwd=self.ws)
        self.assertEqual(git("rev-parse", "feat/x", cwd=remote), head)
        self.assertEqual((feature / "work.txt").read_text(), "edited\n")

    def test_a_termination_of_a_merges_group_during_its_checkout_setup_ends_the_setup_in_the_turn(
        self,
    ) -> None:
        arm, log = self.dir / "arm", self.dir / "setup-log"
        started, release = self.dir / "setup-started", self.dir / "setup-release"
        self.releases.append(release)
        run = [sys.executable, "-B", "-c", CLEANUP, started, log, 4, release]
        setup = f"if [ -e {shlex.quote(str(arm))} ]; then exec {shlex.join(map(str, run))}; fi"
        feature = self.plain(check="true", checkout={"setup": setup})[0]
        self.commit(feature, "own.txt")
        head = self.head("HEAD", feature)
        self.push_commit("plain")
        arm.touch()
        process, out, err = self.start(
            self.epc_argv("feature", "merge", "feat/x"), cwd=self.ws, group=True
        )
        self.until(started.exists, "the running setup")
        os.killpg(process.pid, signal.SIGTERM)
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        self.ended_before_the_next_request(int(started.read_text()))
        self.assertEqual(log.read_text().splitlines()[-1], "exit")
        self.assertEqual(self.head("HEAD", feature), head)

    def test_a_finish_started_while_a_merge_holds_the_turn_builds_on_the_merge(self) -> None:
        push, started, release = self.blocking()
        feature = self.plain(check="true")[0]
        self.commit(feature, "own.txt")
        self.push_commit("plain")
        hook = self.dir / "plain.git" / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\n{push}\n")
        hook.chmod(0o755)
        merging, _, merge_err = self.start(self.epc_argv("feature", "merge", "feat/x"), cwd=self.ws)
        self.until(started.exists, "the merge's push")
        finishing, _, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        release.touch()
        self.assertEqual(merging.wait(timeout=TIMEOUT), 0, merge_err.read_text())
        self.assertEqual(finishing.wait(timeout=TIMEOUT), 0, err.read_text())
        self.assertEqual(
            len(git("rev-list", "--parents", "-n", "1", "HEAD~", cwd=feature).split()), 3
        )


class TaskFinishTurnTest(MergeAndFinishCase):
    def test_epc_task_finish_runs_the_check_task_of_a_workspaces_entry_in_a_turn(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        head = self.head("HEAD", feature)
        out = self.finish("plain#1.1").stdout
        self.assertIn(f"epc: running the check `{self.probe()}` in {checkout}", out)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.in_turn()

    def test_a_finishs_two_checks_read_the_features_head_as_their_base(self) -> None:
        read = self.reading()
        # A passing hook may print a byte outside UTF-8.
        latin = r"printf '\351\n'"
        feature = self.hooked({"commit": f"{latin}; {read}", "task": read})[0]
        head = self.head("HEAD", feature)
        (self.dir / "read").unlink(missing_ok=True)
        self.finish("app#1.1")
        self.assertEqual(self.read(), [f"commit {head}", f"task {head}"])

    def paused_finish(self, reads: bool, blocking: bool = True) -> None:
        """Finishes a task whose check floods stderr, unread until the commit is on origin
        and PAUSE seconds more, then read to its end or else closed."""
        feature, checkout = self.plain(check=FLOODING)
        self.publish(feature)
        bare = self.dir / "plain.git"
        head = self.head("HEAD", feature)
        args = ["task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE]

        def pushed() -> bool:
            return git("rev-parse", "feat/x", cwd=bare) != head

        with self.paused(args, self.ws, pushed, blocking) as (process, stream):
            if reads:
                self.assertIn(FLOODED, stream.read())
            else:
                stream.close()
            self.assertEqual(process.wait(timeout=TIMEOUT), 0)
        self.assertFalse(checkout.exists())
        branches = git("branch", "--format=%(refname:short)", cwd=feature)
        self.assertNotIn("task/feat/x/plain-1.1", branches.splitlines())

    def test_a_finish_whose_one_reader_goes_away_in_a_passing_check_lands_the_task(
        self,
    ) -> None:
        feature, _ = self.plain(check=FLOOD)
        self.publish(feature)
        head = self.head("HEAD", feature)
        argv = self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE)
        process = self.unread(argv, self.ws, "FLOOD", merged=True)
        self.assertEqual(process.wait(timeout=TIMEOUT), 0)
        self.assertEqual(self.head("HEAD~", feature), head)
        self.assertEqual(
            git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), self.head("HEAD", feature)
        )

    def test_a_finish_whose_one_reader_goes_away_in_a_failing_check_changes_nothing(
        self,
    ) -> None:
        feature, checkout = self.plain(check=f"{FLOOD}; exit 1")
        bare = self.dir / "plain.git"
        self.publish(feature)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["remotes"]["origin"] = "https://github.com/example/plain.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/plain")
        host.permission("example/plain", "alice", "write")
        body = "## Tasks\n\n- [ ] `#1.1` First: Planned"
        host.issue("example/plain", 1, "alice", title="`feat/x`: a feature", body=body)
        self.env = dict(self.env, **host.env())
        head, refs = self.head("HEAD", feature), git("for-each-ref", cwd=bare)
        argv = self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE)
        process = self.unread(argv, self.ws, "FLOOD", merged=True)
        self.assertEqual(process.wait(timeout=TIMEOUT), 1)
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertEqual(git("for-each-ref", cwd=bare), refs)
        self.assertEqual(host.issues["example/plain"][1]["body"], body)

    def test_a_finish_whose_reader_pauses_and_then_goes_away_lands_the_task_and_exits_0(
        self,
    ) -> None:
        self.paused_finish(reads=False)

    def test_a_finish_whose_reader_pauses_and_then_reads_on_lands_the_task_and_exits_0(
        self,
    ) -> None:
        self.paused_finish(reads=True)

    def test_a_finish_with_a_non_blocking_stderr_whose_reader_pauses_loses_no_output(
        self,
    ) -> None:
        self.paused_finish(reads=True, blocking=False)

    def test_epc_check_with_no_reader_from_the_start_reports_a_silent_failing_check(
        self,
    ) -> None:
        checkout = self.standalone({"check": "exit 3"})
        read, write = os.pipe()
        os.close(read)
        self.addCleanup(os.close, write)
        process = subprocess.run(
            [str(a) for a in self.epc_argv("check")],
            cwd=checkout,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=write,
            stderr=write,
            timeout=TIMEOUT,
        )
        self.assertEqual(process.returncode, 1)

    def test_a_finish_waiting_for_the_turn_leaves_its_task_worktree_on_the_task_branch(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        head = self.head("HEAD", feature)
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        self.kept(feature, checkout, "app#1.1", head)
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 0, out.read_text() + err.read_text())
        self.assertIn(f"epc: running the check `{self.probe()}` in {checkout}", out.read_text())
        self.assertEqual(self.head("HEAD~", feature), head)
        self.in_turn()

    def test_finishes_started_together_each_check_once_the_tree_each_pushes(self) -> None:
        ran = shlex.quote(str(self.dir / "ran"))
        feature = self.hooked(f'echo "$(git rev-parse HEAD) $(git write-tree)" >>{ran}')[0]
        self.epc("task", "start", "app#1.2", "feat/x", cwd=self.ws)
        self.commit(self.ws / ".tasks" / "feat/x" / "app-1.2" / "app", "other.txt")
        base = self.head("HEAD", feature)
        (self.dir / "ran").unlink(missing_ok=True)
        results = self.queued(
            *(
                self.epc_argv("task", "finish", task, "feat/x", "-m", MESSAGE)
                for task in ("app#1.1", "app#1.2")
            )
        )
        self.assertEqual([status for status, _ in results], [0, 0], results)
        first, second = git("rev-list", "--reverse", f"{base}..HEAD", cwd=feature).split()
        self.assertEqual(
            (self.dir / "ran").read_text().splitlines(),
            [
                f"{parent} {git('rev-parse', f'{commit}^{{tree}}', cwd=feature)}"
                for parent, commit in ((base, first), (first, second))
            ],
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.dir / "app.git"), second)

    def test_a_second_finish_of_a_task_is_refused_while_the_first_is_at_work(self) -> None:
        argv = self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE)
        rerun = "run `epc task finish app#1.1 feat/x -m <message>` again\n"
        for in_turn in (True, False):
            with self.subTest(in_turn=in_turn):
                self.setUp()
                check, started, release = self.blocking()
                # check.commit alone takes no check turn: git's hook runs it.
                feature, checkout = self.hooked(check if in_turn else {"commit": check})
                head = self.head("HEAD", feature)
                started.unlink(missing_ok=True)
                first, _, first_err = self.start(argv, cwd=self.ws)
                self.until(started.exists, "the check")
                held = git("status", "--porcelain", "--branch", cwd=checkout)
                second, _, second_err = self.start(argv, cwd=self.ws)
                self.assertEqual(second.wait(timeout=TIMEOUT), 1)
                self.assertTrue(second_err.read_text().endswith(rerun), second_err.read_text())
                self.assertEqual(git("status", "--porcelain", "--branch", cwd=checkout), held)
                release.touch()
                self.assertEqual(first.wait(timeout=TIMEOUT), 0, first_err.read_text())
                self.assertEqual(self.head("HEAD~", feature), head)
                self.assertFalse(checkout.exists())

    def test_a_finish_rebuilds_and_checks_once_more_in_the_same_turn_where_origins_branch_moved(
        self,
    ) -> None:
        ws, feature = self.feature()
        self.publish(feature)
        self.set_check(feature, f"{self.probe()} && {self.mover(1)}")
        self.publish(feature)
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        self.commit(ws / ".tasks" / "feat/x" / "app-1.1" / "app")
        out = self.finish("app#1.1").stdout
        self.assertIn("building the task again onto its new head", out)
        first, second = records(self.record)
        self.assertTrue(first["held"] and second["held"])
        self.assertEqual(first["marker"], second["marker"])
        self.assertEqual(git("log", "-1", "--format=%s", "HEAD~", cwd=feature), "feat: move 0")

    def test_a_finish_refuses_its_message_while_another_command_holds_the_turn(self) -> None:
        self.hooked(self.probe())
        self.hold()
        stderr = subprocess.run(
            [str(a) for a in self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", "")],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        ).stderr
        self.assertIn("the commit message is empty", stderr)
        self.assertNotIn(WAITING, stderr)

    def message_hook(self, primary: Path, name: str, script: str) -> Path:
        hook = primary / ".git" / "hooks" / name
        hook.write_text(f"#!/bin/sh\n{script}\n")
        hook.chmod(0o755)
        return hook

    def test_a_finish_refuses_conflicts_while_another_command_holds_the_turn(self) -> None:
        feature, checkout = self.plain(check="true")
        bare = self.dir / "plain.git"
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["remotes"]["origin"] = "https://github.com/example/plain.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/plain")
        host.permission("example/plain", "alice", "write")
        body = "## Tasks\n\n- [ ] `#1.1` First: Planned"
        host.issue("example/plain", 1, "alice", title="`feat/x`: a feature", body=body)
        self.env = dict(self.env, **host.env())
        release = self.hold()

        def refused(*said: str) -> None:
            head, origin = self.head("HEAD", feature), git("for-each-ref", cwd=bare)
            task = self.head("HEAD", checkout)
            process, out, err = self.start(
                self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
            )
            self.until(
                lambda: process.poll() is not None or WAITING in err.read_text(), "the finish"
            )
            self.assertNotIn(WAITING, err.read_text())
            self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
            for value in said:
                self.assertIn(value, err.read_text())
            self.kept(feature, checkout, "plain#1.1", head)
            self.assertEqual(self.head("HEAD", checkout), task)
            self.assertEqual(git("for-each-ref", cwd=bare), origin)
            self.assertEqual(host.writes, [])

        def merge(source: str) -> None:
            git("merge", "-q", "-X", "ours", "--no-edit", source, cwd=checkout)

        with self.subTest("a conflict with the feature"):
            self.commit_file(feature, "work.txt", "the feature's\n")
            said = "resolve the conflicts there and commit"
            refused("conflicts with feat/x in work.txt", "merge feat/x into task/", said)
            merge("feat/x")
        with self.subTest("a conflict with origin's feature alone"):
            self.publish(feature)
            theirs = self.scratch("plain")
            git("checkout", "-q", "feat/x", cwd=theirs)
            self.commit_file(theirs, "work.txt", "origin's\n")
            git("push", "-q", "origin", "feat/x", cwd=theirs)
            refused("conflicts with feat/x in work.txt", "merge origin/feat/x into task/")
            merge("origin/feat/x")
        release.touch()
        self.finish("plain#1.1")

    def commit_file(self, checkout: Path, name: str, content: str) -> None:
        (checkout / name).write_text(content)
        git("add", "-A", cwd=checkout)
        git("commit", "-qm", f"feat: {name}", cwd=checkout)

    def test_a_finish_takes_a_task_that_merged_what_origins_feature_has(self) -> None:
        feature, checkout = self.plain()
        self.publish(feature)
        local = self.head("HEAD", feature)
        theirs = self.advance("plain", "feat/x", "theirs.txt")
        git("fetch", "-q", "origin", cwd=checkout)
        git("merge", "-q", "--no-edit", "origin/feat/x", cwd=checkout)
        self.assertEqual(self.head("HEAD", feature), local)
        self.finish("plain#1.1")
        self.assertEqual(self.head("HEAD~", feature), theirs)

    def test_a_finish_refuses_a_feature_that_moved_into_a_conflict_while_it_waited(self) -> None:
        feature, checkout = self.plain(check="true")
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        self.commit_file(feature, "work.txt", "the feature's\n")
        head = self.head("HEAD", feature)
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        self.assertIn("conflicts with feat/x in work.txt", err.read_text())
        self.assertIn("resolve the conflicts there and commit", err.read_text())
        self.kept(feature, checkout, "plain#1.1", head)

    def reviewed(self, check: str) -> tuple[Path, Path, Callable[..., None]]:
        """(the feature worktree, the task worktree, what records a round with an unruled defect,
        given a change a round of it without findings)
        of plain#1.1, whose feature issue is on the host stub."""
        feature, checkout = self.plain(check=check)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["remotes"]["origin"] = "https://github.com/example/plain.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        self.host = host
        host.repo("example/plain")
        host.permission("example/plain", "alice", "write")
        body = "## Tasks\n\n- [ ] `#1.1` First: Planned"
        host.issue("example/plain", 1, "alice", title="`feat/x`: a feature", body=body)
        self.env = dict(self.env, **host.env())

        def record(clean: str = "") -> None:
            finding = {"kind": "defect", "size": "md", "at": "a.py:1", "text": "broken"}
            held = {"size": "md", "ranges": [], "findings": [] if clean else [finding]}
            held["change"] = clean
            data = {"review": "#1.1", "rounds": [held]}
            text = f"<!-- epc-review {json.dumps(data)} -->\n### Task review\n"
            # A second record would be refused as such.
            host.answers["/repos/example/plain/issues/1/comments"].clear()
            host.comment("example/plain", 1, "alice", text, "2026-01-01T00:00:00Z")

        return feature, checkout, record

    def test_a_finish_refuses_ahead_of_its_check_what_changed_while_it_waited(self) -> None:
        feature, checkout, record = self.reviewed(self.probe())
        head = self.head("HEAD", feature)

        def another() -> None:
            self.commit(checkout, "later.txt")

        for name, change, said in (
            ("another change", another, "changed since round 1"),
            ("a defect without a ruling", record, "finding 1 has no ruling"),
        ):
            with self.subTest(name):
                # A round without findings holds the change that the finish begins with.
                record(features.change_id(checkout, "feat/x", "HEAD"))
                release = self.hold()
                process, out, err = self.start(
                    self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
                    cwd=self.ws,
                )
                self.until(lambda: WAITING in err.read_text(), "the waiting line")
                change()
                release.touch()
                self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text())
                self.assertIn(said, err.read_text())
                self.assertIn("`epc task finish plain#1.1 feat/x -m <message>`", err.read_text())
                self.assertEqual(records(self.record), [])
                self.kept(feature, checkout, "plain#1.1", head)

    def test_a_finish_judges_the_review_again_once_its_check_passed_and_ahead_of_a_rebuild(
        self,
    ) -> None:
        for at in ("the check", "a push that origin's moved feature refuses"):
            with self.subTest(at):
                self.stop_all()
                self.setUp()
                stop, started, release = self.blocking()
                pushing = at != "the check"
                check = self.probe() if pushing else f"{self.probe()} && {stop}"
                feature, checkout, record = self.reviewed(check)
                self.publish(feature)
                if pushing:
                    hook = self.dir / "plain.git" / "hooks" / "pre-receive"
                    hook.write_text(f"#!/bin/sh\n{stop}\n")
                    hook.chmod(0o755)
                head = self.head("HEAD", feature)
                process, out, err = self.start(
                    self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
                    cwd=self.ws,
                )
                self.until(started.exists, at)
                record()
                if pushing:
                    head = self.advance("plain", "feat/x", "theirs.txt")
                release.touch()
                self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text())
                self.assertIn("finding 1 has no ruling", err.read_text())
                self.assertEqual(len(records(self.record)), 1)
                self.assertEqual(git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), head)
                self.kept(feature, checkout, "plain#1.1", head)

    def test_a_finish_that_stops_leaves_what_was_staged_beside_it_uncommitted_and_names_it(
        self,
    ) -> None:
        # What someone or a hook stages in the task worktree while a commit hook runs.
        stage = "echo new >new.txt; echo edited >>work.txt; git add new.txt work.txt"
        for name in (
            "pre-commit refuses",
            "commit-msg refuses",
            "the check fails",
            "the push is refused",
            "the feature moves",
            "the finish is killed",
            "the finish is killed during git commit",
            "nothing staged",
        ):
            with self.subTest(name):
                self.stop_all()
                self.setUp()
                killed, started = self.running()
                flag = shlex.quote(str(self.dir / "first"))
                once = f"! mkdir {flag} 2>/dev/null"
                move = shlex.join(
                    [
                        "git",
                        "-C",
                        str(self.ws / "feat/x" / "plain"),
                        "-c",
                        "core.hooksPath=/dev/null",
                    ]
                    + ["commit", "-q", "--allow-empty", "-m", "feat: move"]
                )
                check = {
                    "the check fails": once,
                    "nothing staged": once,
                    "the feature moves": f"if mkdir {flag} 2>/dev/null; then {move}; fi",
                    "the finish is killed": killed,
                }.get(name, "true")
                feature, checkout = self.plain(check=check)
                primary, hooks = self.ws / "main" / "plain", []
                if name != "nothing staged":
                    ends = "exit 1" if name == "pre-commit refuses" else "true"
                    hooks.append(self.message_hook(primary, "pre-commit", f"{stage}; {ends}"))
                if name == "commit-msg refuses":
                    hooks.append(self.message_hook(primary, "commit-msg", "exit 1"))
                if name == "the push is refused":
                    self.publish(feature)
                    self.deny_pushes(self.dir / "plain.git")
                if name == "the finish is killed during git commit":
                    hooks.append(self.message_hook(primary, "post-commit", killed))
                if name.startswith("the finish is killed"):
                    argv = self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE)
                    process = self.start(argv, cwd=self.ws, group=True)[0]
                    self.until(started.exists, "the check or the hook")
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=TIMEOUT)
                    (self.dir / "running-release").touch()
                stderr = self.finish("plain#1.1", ok=False).stderr
                self.assertEqual(
                    git("branch", "--show-current", cwd=checkout), "task/feat/x/plain-1.1"
                )
                status = git("status", "--porcelain", cwd=checkout)
                self.assertNotIn("work.txt", git("ls-tree", "--name-only", "feat/x", cwd=primary))
                if name == "nothing staged":
                    self.assertEqual(status, "")
                    self.assertNotIn("meanwhile", stderr)
                else:
                    self.assertEqual(status.splitlines(), ["A  new.txt", "M  work.txt"])
                    self.assertIn("new.txt, work.txt", stderr)
                for hook in hooks:
                    hook.unlink()
                if name == "the push is refused":
                    (self.dir / "plain.git" / "hooks" / "pre-receive").unlink()
                git("reset", "-q", "--hard", cwd=checkout)
                self.finish("plain#1.1")
                names = git("show", "--name-only", "--format=", "feat/x", cwd=primary)
                self.assertEqual(names.split(), ["work.txt"])

    def test_a_finish_leaves_a_worktree_that_someone_detached_its_files_and_names_what_they_staged(
        self,
    ) -> None:
        _, checkout = self.plain()
        early = self.head("HEAD", checkout)
        self.commit(checkout, "later.txt")
        git("switch", "-q", "--detach", early, cwd=checkout)
        (checkout / "mine.txt").write_text("mine\n")
        git("add", "mine.txt", cwd=checkout)
        self.assertIn("mine.txt", self.finish("plain#1.1", ok=False).stderr)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  mine.txt")
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/plain-1.1")

    def test_a_finish_after_one_whose_switch_was_refused_leaves_a_detached_worktree_its_files(
        self,
    ) -> None:
        feature, checkout = self.plain()
        common = Path(git("rev-parse", "--git-common-dir", cwd=self.ws / "main" / "plain"))
        exclude = self.ws / "main" / "plain" / common / "info" / "exclude"
        exclude.write_text("out.log\n")
        (checkout / "out.log").write_text("mine\n")
        (feature / "out.log").write_text("theirs\n")
        git("add", "-f", "out.log", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: log", cwd=feature)
        self.assertIn("out.log", self.finish("plain#1.1", ok=False).stderr)
        (checkout / "out.log").unlink()
        git("switch", "-q", "--detach", "feat/x", cwd=checkout)
        (checkout / "mine.txt").write_text("mine\n")
        git("add", "mine.txt", cwd=checkout)
        self.assertIn("mine.txt", self.finish("plain#1.1", ok=False).stderr)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  mine.txt")

    def test_a_finish_drops_what_one_killed_ahead_of_its_switch_recorded(self) -> None:
        _, checkout = self.plain()
        primary, branch = self.ws / "main" / "plain", "task/feat/x/plain-1.1"
        built = git("commit-tree", "-p", "feat/x", "-m", "merge", f"{branch}^{{tree}}", cwd=primary)
        git("config", f"branch.{branch}.{features.MERGE_KEY}", built, cwd=primary)
        loose = checkout / "loose.txt"
        loose.write_text("loose\n")
        self.assertIn("loose.txt", self.finish("plain#1.1", ok=False).stderr)
        loose.unlink()
        git("switch", "-q", "--detach", "feat/x", cwd=checkout)
        (checkout / "mine.txt").write_text("mine\n")
        git("add", "mine.txt", cwd=checkout)
        self.assertIn("mine.txt", self.finish("plain#1.1", ok=False).stderr)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  mine.txt")

    def test_a_finish_judges_the_change_it_built(self) -> None:
        feature, checkout, record = self.reviewed(self.probe())
        head = self.head("HEAD", feature)
        record(features.change_id(checkout, "feat/x", "HEAD"))
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        # A commit that lands between the read of the record and the merge of the task.
        comments = "/repos/example/plain/issues/1/comments"
        self.host.server.after[comments] = [lambda: self.commit(checkout, "later.txt")]
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        self.assertIn("changed since round 1", err.read_text())
        self.kept(feature, checkout, "plain#1.1", head)

    def test_a_finish_takes_a_task_whose_feature_takes_in_what_it_merged_while_it_waits(
        self,
    ) -> None:
        feature, checkout = self.plain(check="true")
        primary = self.ws / "main" / "plain"
        git("branch", "other", "feat/x", cwd=primary)
        git("switch", "-q", "--detach", "other", cwd=primary)
        self.commit_file(primary, "other.txt", "other\n")
        git("branch", "-f", "other", "HEAD", cwd=primary)
        git("merge", "-q", "--no-edit", "other", cwd=checkout)
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        git("merge", "-q", "--ff-only", "other", cwd=feature)
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 0, out.read_text() + err.read_text())

    def test_a_finish_reads_the_tasks_line_again_once_its_check_passed(self) -> None:
        for name, said in (
            ("blocked", "is Blocked by #900"),
            ("unread", "cannot read example/plain#1"),
            ("merged", "cannot read the head of example/plain#7"),
            ("a broken config", "epicycle.json"),
        ):
            with self.subTest(name):
                self.stop_all()
                self.setUp()
                check, started, release = self.blocking()
                feature, checkout, _ = self.reviewed(check)
                self.publish(feature)
                head = self.head("HEAD", feature)
                process, out, err = self.start(
                    self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
                    cwd=self.ws,
                )
                self.until(started.exists, "the check")
                if name == "blocked":
                    body = "## Tasks\n\n- [ ] `#1.1` First: Blocked by #900"
                    self.host.edit("example/plain", 1, body=body)
                elif name == "unread":
                    self.host.deny("/repos/example/plain/issues/1", 503, "unavailable")
                elif name == "merged":
                    self.host.pull("example/plain", 7, "alice", head="feat/x", merged=True)
                else:
                    (self.ws / "epicycle.json").write_text("{")
                release.touch()
                self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text())
                self.assertIn(said, err.read_text())
                if name in ("merged", "a broken config"):
                    self.assertIn(
                        "`epc task finish plain#1.1 feat/x -m <message>`", err.read_text()
                    )
                self.assertEqual(git("rev-parse", "feat/x", cwd=self.dir / "plain.git"), head)
                self.kept(feature, checkout, "plain#1.1", head)

    def test_a_message_that_a_hook_refuses_ends_the_finish_ahead_of_the_check(self) -> None:
        ran = self.dir / "ran"
        feature, checkout = self.plain(check=f"touch {shlex.quote(str(ran))}")
        head, task = self.head("HEAD", feature), self.head("HEAD", checkout)
        primary = self.ws / "main" / "plain"
        hook = self.message_hook(primary, "commit-msg", "echo no ticket >&2; exit 1")
        stderr = self.finish("plain#1.1", ok=False).stderr
        self.assertIn("no ticket", stderr)
        self.assertNotIn("merge feat/x", stderr)
        self.assertNotIn("meanwhile", stderr)
        self.assertIn("`epc task finish plain#1.1 feat/x -m <message>`", stderr)
        self.assertFalse(ran.exists())
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertEqual(self.head("HEAD", checkout), task)
        hook.unlink()
        self.finish("plain#1.1")
        self.assertTrue(ran.exists())

    def test_a_check_of_the_staged_files_finds_them_and_the_feature_gets_the_judged_commit(
        self,
    ) -> None:
        feature = self.plain(check="! git diff --cached --quiet")[0]
        judged = self.dir / "judged"
        record = f"git rev-parse HEAD >>{shlex.quote(str(judged))}"
        self.message_hook(self.ws / "main" / "plain", "post-commit", record)
        self.finish("plain#1.1")
        self.assertEqual(judged.read_text().split(), [self.head("HEAD", feature)])

    def test_a_file_that_a_hook_staged_is_checked_and_stays_staged_where_the_check_fails(
        self,
    ) -> None:
        seen, flag = self.dir / "seen", shlex.quote(str(self.dir / "failed"))
        check = f"git diff --cached --name-only >>{shlex.quote(str(seen))}; ! mkdir {flag}"
        feature, checkout = self.plain(check=check)
        self.message_hook(self.ws / "main" / "plain", "pre-commit", STAGE_HOOKED)
        head, task = self.head("HEAD", feature), self.head("HEAD", checkout)
        stderr = self.finish("plain#1.1", ok=False).stderr
        self.assertIn("hooked.txt", stderr)
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(self.head("HEAD", checkout), task)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  hooked.txt")
        self.assertEqual(seen.read_text().split(), ["hooked.txt", "work.txt"])
        git("reset", "-q", "--hard", cwd=checkout)
        self.finish("plain#1.1")
        names = git("show", "--name-only", "--format=", "HEAD", cwd=feature)
        self.assertEqual(names.split(), ["hooked.txt", "work.txt"])

    def test_a_finish_ended_during_its_check_leaves_a_rerun_that_lands_the_task(self) -> None:
        for signum in (signal.SIGHUP, signal.SIGKILL):
            with self.subTest(signum.name):
                self.setUp()
                check, started = self.running()
                feature, checkout = self.plain(check=check)
                head = self.head("HEAD", feature)
                argv = self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE)
                process, out, err = self.start(argv, cwd=self.ws, group=True)
                self.until(started.exists, "the check")
                os.killpg(process.pid, signum)
                process.wait(timeout=TIMEOUT)
                if signum == signal.SIGHUP:
                    self.assertNotIn("meanwhile", err.read_text())
                    self.kept(feature, checkout, "plain#1.1", head)
                (self.dir / "running-release").touch()
                self.finish("plain#1.1")
                self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_task_of_a_killed_finish_can_take_the_merge_of_a_feature_that_conflicts_since(
        self,
    ) -> None:
        check, started = self.running()
        feature, checkout = self.plain(check=check)
        process, _, _ = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
            cwd=self.ws,
            group=True,
        )
        self.until(started.exists, "the check")
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=TIMEOUT)
        (self.dir / "running-release").touch()
        (feature / "work.txt").write_text("another\n")
        git("add", "work.txt", cwd=feature)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "feat: another", cwd=feature)
        self.assertIn("work.txt", self.finish("plain#1.1", ok=False).stderr)
        git("-c", "core.hooksPath=/dev/null", "merge", "-q", "-X", "ours", "feat/x", cwd=checkout)
        self.finish("plain#1.1")
        self.assertEqual(git("log", "-1", "--format=%s", "HEAD~", cwd=feature), "feat: another")

    def test_a_finish_refuses_files_that_a_commit_hook_left_uncommitted_ahead_of_the_check(
        self,
    ) -> None:
        ran = self.dir / "ran"
        feature = self.plain(check=f"touch {shlex.quote(str(ran))}")[0]
        self.message_hook(self.ws / "main" / "plain", "post-commit", STAGE_HOOKED)
        head = self.head("HEAD", feature)
        stderr = self.finish("plain#1.1", ok=False).stderr
        self.assertEqual(stderr.count("hooked.txt"), 1, stderr)
        self.assertFalse(ran.exists())
        self.assertEqual(self.head("HEAD", feature), head)

    def test_a_finish_and_a_merge_where_only_check_feature_is_named_wait_for_epc_feature_check(
        self,
    ) -> None:
        check, started, release = self.blocking()
        self.hooked({"feature": check})
        self.advance("app", "main")
        checking = self.start(self.epc_argv("feature", "check", "feat/x"), cwd=self.ws)
        self.until(started.exists, "the check")
        waiting = [checking]
        for argv in (
            ("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE),
            ("feature", "merge", "feat/x", "main", "--repo", "app"),
        ):
            process, out, err = self.start(self.epc_argv(*argv), cwd=self.ws)
            self.until(
                lambda: process.poll() is not None or WAITING in err.read_text(), "the command"
            )
            self.assertIn(WAITING, err.read_text())
            waiting.append((process, out, err))
        release.touch()
        for process, out, err in waiting:
            self.assertEqual(process.wait(timeout=TIMEOUT), 0, out.read_text() + err.read_text())

    def test_a_finish_hung_up_after_its_commit_names_no_commit_as_changed_meanwhile(self) -> None:
        feature, checkout = self.plain()
        head = self.head("HEAD", feature)
        hook, started = self.running()
        self.message_hook(self.ws / "main" / "plain", "pre-commit", STAGE_HOOKED)
        self.message_hook(self.ws / "main" / "plain", "post-commit", hook)
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
            cwd=self.ws,
            group=True,
        )
        self.until(started.exists, "the post-commit hook")
        os.killpg(process.pid, signal.SIGHUP)
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGHUP, out.read_text() + err.read_text()
        )
        self.assertIn("hooked.txt", err.read_text())
        self.assertNotIn("from the commit", err.read_text())
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(git("status", "--porcelain", cwd=checkout), "A  hooked.txt")

    def test_a_finish_rebuilds_on_a_feature_that_its_check_moved(self) -> None:
        flag = shlex.quote(str(self.dir / "moved"))
        feature = self.ws / "feat/x" / "plain"
        move = shlex.join(
            ["git", "-C", str(feature), "-c", "core.hooksPath=/dev/null", "commit", "-q"]
            + ["--allow-empty", "-m", "feat: move"]
        )
        self.plain(check=f"if mkdir {flag} 2>/dev/null; then {move}; fi")
        primary = self.ws / "main" / "plain"
        for name in ("with origin", "without origin"):
            with self.subTest(name):
                if name == "without origin":
                    git("remote", "remove", "origin", cwd=primary)
                    os.rmdir(self.dir / "moved")
                    self.epc("task", "start", "plain#1.2", "feat/x", cwd=self.ws)
                    self.commit(self.ws / ".tasks" / "feat/x" / "plain-1.2" / "plain", "two.txt")
                task = "plain#1.1" if name == "with origin" else "plain#1.2"
                out = self.finish(task).stdout
                self.assertIn("building the task again onto its new head", out)
                self.assertEqual(
                    git("log", "-1", "--format=%s", "HEAD~", cwd=feature), "feat: move"
                )

    def test_a_finish_whose_pr_turns_ready_or_closes_while_it_waits_is_refused_in_the_turn(
        self,
    ) -> None:
        feature, checkout = self.plain(check=self.probe())
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["remotes"]["origin"] = "https://github.com/example/plain.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/plain")
        host.permission("example/plain", "alice", "write")
        body = "## Tasks\n\n- [ ] `#1.1` First: Planned"
        host.issue("example/plain", 1, "alice", title="`feat/x`: a feature", body=body)
        self.env = dict(self.env, **host.env())
        head = self.head("HEAD", feature)
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        host.pull("example/plain", 7, "alice", head="feat/x")
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        self.assertIn("run `epc pr draft 7`", err.read_text())
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertEqual(records(self.record), [])
        host.pull("example/plain", 7, "alice", head="feat/x", draft=True)
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        host.pull("example/plain", 7, "alice", head="feat/x", state="closed")
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        self.assertIn("example/plain#7", err.read_text())
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertEqual(records(self.record), [])

    def test_a_feature_whose_pr_leaves_draft_during_the_check_takes_no_push(self) -> None:
        check, started, release = self.blocking()
        feature, checkout = self.plain(check=check)
        bare = self.dir / "plain.git"
        self.commit(feature, "first.txt")
        self.publish(feature)
        head = self.head("HEAD", feature)
        data = json.loads((self.ws / "epicycle.json").read_text())
        data["repos"]["plain"]["remotes"]["origin"] = "https://github.com/example/plain.git"
        (self.ws / "epicycle.json").write_text(json.dumps(data))
        host = HostStub().__enter__()
        self.addCleanup(host.__exit__)
        host.repo("example/plain")
        host.permission("example/plain", "alice", "write")
        body = "## Tasks\n\n- [ ] `#1.1` First: Planned"
        host.issue("example/plain", 1, "alice", title="`feat/x`: a feature", body=body)
        self.env = dict(self.env, **host.env())

        def pull(**state: Any) -> None:
            host.pull(
                "example/plain", 7, "alice", head="feat/x", sha=head, body="- Closes #1", **state
            )

        def merge() -> None:
            """The user's merge commit on the host, which deletes the branch."""
            clone = self.scratch("plain")
            message = ("-m", "Merge feat/x")
            git("merge", "-q", "--no-ff", *message, "origin/feat/x", cwd=clone)
            git("push", "-q", "origin", "HEAD:main", ":feat/x", cwd=clone)
            pull(merged=True)

        for name, change, said in (
            ("ready", lambda: pull(draft=False), "run `epc pr draft 7`"),
            ("closed", lambda: pull(state="closed"), "example/plain#7"),
            ("merged", merge, "epc task cancel plain#1.1"),
        ):
            with self.subTest(name):
                for path in (started, release, self.dir / "first"):
                    if path.exists():
                        path.rmdir() if path.is_dir() else path.unlink()
                pull(draft=True)
                process, out, err = self.start(
                    self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
                    cwd=self.ws,
                )
                self.until(started.exists, "the check")
                change()
                before = git("for-each-ref", cwd=bare)
                release.touch()
                status = process.wait(timeout=TIMEOUT)
                self.assertEqual(status, 1, out.read_text() + err.read_text())
                self.assertIn(said, err.read_text())
                self.assertEqual(git("for-each-ref", cwd=bare), before)
                self.kept(feature, checkout, "plain#1.1", head)
        with self.subTest("a rerun after the merge"):
            result = self.finish("plain#1.1", ok=False)
            self.assertIn("example/plain#7", result.stderr)
            self.assertNotIn("running the check", result.stdout)
            self.assertEqual(git("branch", "--list", cwd=bare), "* main")

    def test_a_task_worktree_removed_while_its_finish_waits_is_refused_in_one_line(
        self,
    ) -> None:
        feature, checkout = self.plain(check="true")
        head = self.head("HEAD", feature)
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        git("worktree", "remove", str(checkout), cwd=feature)
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        (line,) = [line for line in err.read_text().splitlines() if not line.startswith("epc: ")]
        self.assertTrue(
            line.endswith("run `epc task finish plain#1.1 feat/x -m <message>` again"), line
        )
        self.assertEqual(self.head("HEAD", feature), head)

    def test_a_task_worktree_edited_while_its_finish_waits_is_refused_and_keeps_the_edit(
        self,
    ) -> None:
        feature, checkout = self.hooked(self.probe())
        head = self.head("HEAD", feature)
        release = self.hold()
        process, out, err = self.start(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE), cwd=self.ws
        )
        self.until(lambda: WAITING in err.read_text(), "the waiting line")
        (checkout / "work.txt").write_text("edited\n")
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 1, out.read_text() + err.read_text())
        self.assertIn(f"{checkout} has uncommitted changes", err.read_text())
        self.assertEqual((checkout / "work.txt").read_text(), "edited\n")
        self.assertEqual(self.head("HEAD", feature), head)
        self.assertEqual(records(self.record), [])

    def test_a_finish_hung_up_during_its_commits_check_ends_that_check_and_commits_nothing(
        self,
    ) -> None:
        check, started = self.running()
        feature, checkout = self.hooked({"task": "true", "commit": check})
        head = self.head("HEAD", feature)
        pid = self.ended_while_running(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE),
            self.ws,
            started,
            signal.SIGHUP,
        )
        self.ended_before_the_next_request(pid)
        self.kept(feature, checkout, "app#1.1", head)

    def test_a_finish_naming_check_commit_alone_ended_during_it_ends_it_and_commits_nothing(
        self,
    ) -> None:
        check, started = self.running()
        feature, checkout = self.hooked({"commit": check})
        head = self.head("HEAD", feature)
        pid = self.ended_while_running(
            self.epc_argv("task", "finish", "app#1.1", "feat/x", "-m", MESSAGE), self.ws, started
        )
        self.ended_before_the_next_request(pid)
        self.kept(feature, checkout, "app#1.1", head)

    def test_after_a_kill_of_a_finishs_group_the_next_request_waits_for_the_job_its_check_left(
        self,
    ) -> None:
        started, release = self.dir / "job-started", self.dir / "job-release"
        self.releases.append(release)
        job = [sys.executable, "-B", "-c", JOB, str(ROOT / "lib"), str(started), str(release)]
        self.plain(check=shlex.join(job))
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
            cwd=self.ws,
            env=dict(self.env, TMPDIR=str(self.dir)),
            group=True,
        )
        self.until(started.exists, "the job")
        pid = int(started.read_text())
        self.addCleanup(self.end, pid)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=TIMEOUT)
        next_request, next_out, next_err = self.start(
            [KIT_BIN / "epc", "lock", "--", sys.executable, "-B", "-c", ENDED, pid]
        )
        self.until(lambda: "waiting for" in next_err.read_text(), "the next request's waiting line")
        self.assertIsNone(next_request.poll())
        release.touch()
        self.assertEqual(next_request.wait(timeout=TIMEOUT), 0, next_err.read_text())
        self.assertEqual(next_out.read_text(), "ended\n")

    def test_after_a_kill_of_a_finish_a_commit_of_what_it_left_passes_its_rerun(self) -> None:
        check, started, _ = self.blocking()
        feature, checkout = self.plain(check=check)
        self.commit(checkout, "more.txt")
        process, out, err = self.start(
            self.epc_argv("task", "finish", "plain#1.1", "feat/x", "-m", MESSAGE),
            cwd=self.ws,
            env=dict(self.env, TMPDIR=str(self.dir)),
            group=True,
        )
        self.until(started.exists, "the check")
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=TIMEOUT)
        git("commit", "-qm", "feat: what the finish left", cwd=checkout)
        self.finish("plain#1.1")
        self.assertEqual(
            git("diff", "--name-only", "HEAD~", "HEAD", cwd=feature).splitlines(),
            ["more.txt", "work.txt"],
        )

    def test_epc_task_finish_whose_check_commit_fails_leaves_both_branches_as_they_were(
        self,
    ) -> None:
        flag = self.dir / "passes"
        check = f"echo said-by-the-hook >&2; test -e {shlex.quote(str(flag))}"
        ws, feature = self.feature()
        self.set_check(feature, {"commit": check})
        self.epc("task", "start", "app#1.1", "feat/x", cwd=ws)
        checkout = ws / ".tasks" / "feat/x" / "app-1.1" / "app"
        flag.touch()
        self.commit(checkout)
        flag.unlink()
        head, task = self.head("HEAD", feature), self.head("HEAD", checkout)
        failed = self.finish("app#1.1", ok=False)
        self.assertIn("said-by-the-hook", failed.stderr)
        self.assertIn("run `epc task finish app#1.1 feat/x -m <message>` again", failed.stderr)
        self.kept(feature, checkout, "app#1.1", head)
        self.assertEqual(self.head("HEAD", checkout), task)

    def test_a_finish_in_a_checkout_holding_no_check_passes_while_another_turn_is_held(
        self,
    ) -> None:
        feature, checkout = self.plain()
        head = self.head("HEAD", feature)
        self.hold()
        result = self.finish("plain#1.1")
        self.assertNotIn(WAITING, result.stderr)
        self.assertEqual(self.head("HEAD~", feature), head)

    def test_a_finish_whose_check_fails_or_exits_75_keeps_the_feature_branch_and_frees_the_turn(
        self,
    ) -> None:
        feature, checkout = self.plain(check="exit 3")
        head = self.head("HEAD", feature)
        config = self.ws / "epicycle.json"
        for exits, reported in ((3, 3), (75, 1)):
            data = json.loads(config.read_text())
            data["repos"]["plain"]["check"] = f"exit {exits}"
            config.write_text(json.dumps(data))
            with self.subTest(f"a check exiting {exits}"):
                stderr = self.finish("plain#1.1", ok=False).stderr
                self.assertTrue(
                    stderr.startswith(
                        f"epc task finish: the check `exit {exits}` failed (exit {reported}); "
                        "feat/x stays at "
                    ),
                    stderr,
                )
                self.unchanged(feature, checkout, "plain#1.1", head, stderr)
                self.assertEqual(git("branch", "--list", cwd=self.dir / "plain.git"), "* main")
                self.free()

    def test_a_finish_the_lock_refuses_keeps_the_feature_branch_and_names_lock_and_rerun_in_one_line(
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
                "epc task finish: epc lock refused the check turn: "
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
        self.assertEqual(line.count(f"epc: cannot write {blocked / 'cache'}"), 1, line)
        self.assertNotIn("failed (exit", line)
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertEqual(records(self.record), [])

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
        self.ended_before_the_next_request(pid)
        self.releases[-1].touch()
        self.kept(feature, checkout, "plain#1.1", head)
        self.assertFalse((checkout / late).exists())

    def test_where_epc_is_missing_from_path_a_finish_refuses_naming_pipx_install_epicycle(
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

    def test_a_process_a_check_leaves_running_holds_no_finish(self) -> None:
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
            "epc task finish: epc lock refused the check turn; feat/x stays at ",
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
    def test_epc_check_interrupted_in_its_turn_ends_the_check_before_another_request_gets_the_turn(
        self,
    ) -> None:
        check, started = self.running()
        checkout = self.standalone({"check": check})
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started, signal.SIGINT)
        self.ended_before_the_next_request(pid)

    def test_epc_check_ended_as_its_check_forks_processes_ends_each_before_another_request_runs(
        self,
    ) -> None:
        started, head = self.dir / "stream-started", str(self.dir / "stre")
        check = (
            f"touch {shlex.quote(str(started))}; tag={shlex.quote(head)}am; "
            "n=0; while [ $n -lt 1000 ]; do sh -c 'sleep 30; :' \"$tag\" & sleep 0.01; n=$((n + 1)); done"
        )
        checkout = self.standalone({"check": check})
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
        checkout = self.standalone(
            {
                "check": shlex.join(
                    [sys.executable, "-B", "-c", DAEMON, str(left), str(started), str(release)]
                )
            }
        )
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
        checkout = self.standalone({"check": check})
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout, group=True)
        self.until(started.exists, "the running check")
        os.killpg(process.pid, signum)
        self.assertEqual(process.wait(timeout=TIMEOUT), -signum, out.read_text() + err.read_text())
        self.ended_before_the_next_request(int(started.read_text()))

    def test_epc_check_group_sent_sigkill_leaves_no_check_running_when_the_next_request_gets_the_turn(
        self,
    ) -> None:
        self.killed_with_its_group(signal.SIGKILL)

    def test_epc_check_group_sent_sigusr1_leaves_no_check_running_when_the_next_request_gets_the_turn(
        self,
    ) -> None:
        self.killed_with_its_group(signal.SIGUSR1)

    def test_a_group_kill_of_the_caller_leaves_no_job_of_a_checks_own_session_running_beside_the_next_turn(
        self,
    ) -> None:
        started, release = self.dir / "job-started", self.dir / "job-release"
        self.releases.append(release)
        ws, feature = self.feature()
        job = [sys.executable, "-B", "-c", JOB, str(ROOT / "lib"), str(started), str(release)]
        self.set_check(feature, {"task": shlex.join(job)})
        process, out, err = self.start(self.epc_argv("check"), cwd=feature, group=True)
        self.until(started.exists, "the job")
        self.addCleanup(self.end, int(started.read_text()))
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=TIMEOUT)
        pid = int(started.read_text())
        next_request, next_out, next_err = self.start(
            [KIT_BIN / "epc", "lock", "--", sys.executable, "-B", "-c", ENDED, pid]
        )
        self.until(
            lambda: (
                WAITING in next_err.read_text()
                or "waiting for another check" in next_err.read_text()
            ),
            "the next request's waiting line",
        )
        self.assertIsNone(next_request.poll())
        release.touch()
        self.assertEqual(next_request.wait(timeout=TIMEOUT), 0, next_err.read_text())
        self.assertEqual(next_out.read_text(), "ended\n")

    def test_the_check_runs_in_epcs_process_group(self) -> None:
        group = self.dir / "group"
        write = "import os, sys; open(sys.argv[1], 'w').write(str(os.getpgrp()))"
        check = shlex.join([sys.executable, "-B", "-c", write, str(group)])
        checkout = self.standalone({"check": check})
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout, group=True)
        self.assertEqual(process.wait(timeout=TIMEOUT), 0, out.read_text() + err.read_text())
        self.assertEqual(group.read_text(), str(process.pid))

    def test_a_check_that_pipes_an_endless_writer_into_head_n_1_finishes_in_the_turn(self) -> None:
        checkout = self.standalone(
            {"check": f"while :; do echo y; done | head -n 1 >/dev/null; {self.probe()}"}
        )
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

    def test_epc_check_waiting_for_the_turn_still_runs_its_check_once_its_reader_has_gone(
        self,
    ) -> None:
        checkout = self.standalone({"check": f"yes | head -c 300000 >&2; {self.probe()}"})
        release = self.hold()
        process = self.unread(self.epc_argv("check"), checkout, WAITING)
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 0)
        self.in_turn()

    def flooding(self, then: str = "true") -> tuple[Path, Path]:
        """(a repository whose check floods stderr and runs then, the file made in between)."""
        ended = self.dir / "ended"
        check = f"{FLOODING}; touch {shlex.quote(str(ended))}; {then}"
        return self.standalone({"check": check}), ended

    def test_epc_check_whose_reader_pauses_and_then_goes_away_exits_0(self) -> None:
        checkout, ended = self.flooding()
        with self.paused(["check"], checkout, ended.exists) as (process, stream):
            stream.close()
            self.assertEqual(process.wait(timeout=TIMEOUT), 0)

    def test_epc_check_whose_reader_pauses_and_then_reads_on_loses_no_output(self) -> None:
        checkout, ended = self.flooding("echo LAST >&2; exit 3")
        with self.paused(["check"], checkout, ended.exists) as (process, stream):
            output = stream.read()
            self.assertEqual(process.wait(timeout=TIMEOUT), 1)
        check, _, failure = output.partition(b"LAST\n")
        self.assertEqual(check, FLOODED)
        self.assertIn(b"(exit 3)", failure)

    def test_a_signal_ends_epc_checks_wait_for_a_paused_reader(self) -> None:
        checkout, ended = self.flooding()
        for signum, status in ((signal.SIGINT, 130), (signal.SIGTERM, -signal.SIGTERM)):
            with self.subTest(signum=signum):
                ended.unlink(missing_ok=True)
                with self.paused(["check"], checkout, ended.exists) as (process, _):
                    process.send_signal(signum)
                    self.assertEqual(process.wait(timeout=TIMEOUT), status)

    def test_epc_check_waits_for_room_on_a_full_non_blocking_stderr_to_report_a_failing_check(
        self,
    ) -> None:
        ended = self.dir / "ended"
        checkout = self.standalone({"check": f"touch {shlex.quote(str(ended))}; exit 3"})
        read, write = os.pipe()
        os.set_blocking(write, False)
        for size in (4096, 1):
            with contextlib.suppress(BlockingIOError):
                while True:
                    os.write(write, b"x" * size)
        with open(read, "rb") as stream:
            process = self.start_on(write, self.epc_argv("check"), checkout)
            self.until(ended.exists, "the check")
            time.sleep(PAUSE)
            self.assertIn(b"(exit 3)", stream.read())
            self.assertEqual(process.wait(timeout=TIMEOUT), 1)

    def test_epc_check_with_stderr_closed_at_the_start_exits_by_its_checks_status(self) -> None:
        checkout = self.standalone({})
        for then, status in (("true", 0), ("exit 3", 1)):
            with self.subTest(then=then):
                data = {"check": f"echo hi >&2; {then}"}
                (checkout / "epicycle.json").write_text(json.dumps(data))
                argv = ["sh", "-c", 'exec "$@" 2>&-', "sh", *self.epc_argv("check")]
                process = subprocess.run(
                    [str(a) for a in argv],
                    cwd=checkout,
                    env=self.env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    timeout=TIMEOUT,
                )
                self.assertEqual(process.returncode, status)

    def unheard(self, *args: object) -> subprocess.Popen[bytes]:
        """epc lock with args, its stderr a pipe with no reader."""
        read, write = os.pipe()
        os.close(read)
        return self.start_on(write, [KIT_BIN / "epc", "lock", *args], self.dir)

    def test_a_waiting_request_whose_reader_has_gone_runs_its_command_once_the_turn_is_free(
        self,
    ) -> None:
        release, ran = self.hold(), self.dir / "ran"
        process = self.unheard("--", "touch", ran)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=2)
        release.touch()
        self.assertEqual(process.wait(timeout=TIMEOUT), 0)
        self.assertTrue(ran.exists())

    def test_epc_lock_whose_reader_has_gone_keeps_its_exit_status(self) -> None:
        for args, status in ((("--", "no-such-command"), 127), (("--nope",), 75)):
            with self.subTest(args=args):
                self.assertEqual(self.unheard(*args).wait(timeout=TIMEOUT), status)

    def test_a_checks_own_exit_status_75_makes_epc_check_exit_1(self) -> None:
        checkout = self.standalone({"check": "exit 75"})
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
        checkout = self.standalone({"check": check + "; true"})
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout)
        self.until(started.exists, "the running check")
        begun = time.monotonic()
        process.terminate()
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signal.SIGTERM, out.read_text() + err.read_text()
        )
        self.assertLess(time.monotonic() - begun, 20)
        self.ended_before_the_next_request(int(started.read_text()))

    def test_a_second_termination_of_epc_check_kills_its_check_at_once(self) -> None:
        check, started = self.script("ignoring", IGNORING)
        checkout = self.standalone({"check": check + "; true"})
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
        self.ended_before_the_next_request(int(started.read_text()))

    def cleaned_up_when_its_group_is_signalled(self, signum: int) -> None:
        log = self.dir / "group-cleanup-log"
        check, started = self.script("group-cleanup", CLEANUP, log, 1)
        checkout = self.standalone({"check": check})
        process, out, err = self.start(self.epc_argv("check"), cwd=checkout, group=True)
        self.until(started.exists, "the running check")
        os.killpg(process.pid, signum)
        self.assertEqual(
            process.wait(timeout=TIMEOUT), 128 + signum, out.read_text() + err.read_text()
        )
        self.ended_before_the_next_request(int(started.read_text()))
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
        checkout = self.standalone({"check": check})
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started)
        self.ended_before_the_next_request(pid)
        self.assertEqual(log.read_text(), "TERM\nexit\n")

    def test_epc_check_ended_ends_its_checks_orphaned_child_before_another_request_gets_the_turn(
        self,
    ) -> None:
        log = self.dir / "outliving-log"
        check, started = self.script("outliving", CLEANUP, log, 2)
        checkout = self.standalone({"check": check + "; true"})
        pid = self.ended_while_running(self.epc_argv("check"), checkout, started)
        self.ended_before_the_next_request(pid)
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


class ProcessTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.proc = self.dir / "proc"
        self.proc.mkdir()
        self.stat(os.getpid(), 1, start=1)
        self.namespace = {}
        exec(turn.MAP.split("def send")[0], self.namespace)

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
        exec(turn.MAP.split("for signum, handler")[0], namespace)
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


class LoadedTest(unittest.TestCase):
    LIB = Path(turn.__file__).parent

    def kit(self) -> set[str]:
        return {f"epicycle.{path.stem}" for path in self.LIB.glob("*.py")} - {"epicycle.__init__"}

    def loaded(self, code: str) -> set[str]:
        """The modules of the kit that a process holds once it ran code."""
        code = f"import sys; sys.path.insert(0, sys.argv[1]); {code}; print(*sys.modules)"
        run = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.LIB.parent)],
            capture_output=True,
            text=True,
            check=True,
        )
        return self.kit() & set(run.stdout.split())

    def test_a_command_that_writes_starts_with_the_whole_kit_loaded_and_a_read_only_one_without(
        self,
    ) -> None:
        for argv, whole in (
            (["sync"], True),
            (["issue", "edit", "1", "--old", "a", "--new", "b"], True),
            (["doctor", "--fix"], True),
            (["doctor"], False),
            (["worktree", "list"], False),
        ):
            with self.subTest(argv=argv):
                code = (
                    f"from epicycle import cli; args = cli.parser().parse_args({argv}); "
                    "args.run = lambda args: print(*sys.modules) or sys.exit(); "
                    "cli.dispatch(args, '')"
                )
                self.assertEqual(self.loaded(code) == self.kit(), whole)

    def test_a_read_only_command_that_waits_loads_the_whole_kit_first(self) -> None:
        waits = {
            "a check": "from epicycle import turn; turn.run_passing(['true'], '.', {}, turn=False)",
            "a watch": "from epicycle import watch; watch.Waiter('epc watch', sys.stderr, print)",
        }
        for name, wait in waits.items():
            with self.subTest(name):
                self.assertEqual(self.loaded(wait), self.kit())
