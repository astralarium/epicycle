"""`epc lock` and the turn around `epc hook pre-commit`, run through an installed epc."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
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

from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import KIT_BIN
from test_epicycle import ROOT
from test_epicycle import git

from epicycle import hooks
from epicycle import lock
from epicycle.launcher import LOCK_TAKES

# `PROBE <record> <lock/check> [<status>]`: appends a JSON line to record and exits with status.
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
with open(os.path.join(os.path.dirname(check), "holder")) as f:
    holder = f.read()
with open(record, "a") as f:
    f.write(json.dumps({"held": held, "marker": os.environ.get("EPICYCLE_TURN"), "holder": holder}) + "\n")
sys.exit(int(sys.argv[3]) if len(sys.argv) > 3 else 0)
"""

# `HOLD <started> <release>`: marks started, then waits for release.
HOLD = r"""
import os, sys, time
open(sys.argv[1], "w").close()
while not os.path.exists(sys.argv[2]):
    time.sleep(0.02)
"""

# `PARENT <pid file> <command>...`: runs the command as its child, writes the child's pid, waits.
PARENT = r"""
import subprocess, sys, time
child = subprocess.Popen(sys.argv[2:])
with open(sys.argv[1], "w") as f:
    f.write(str(child.pid))
time.sleep(600)
"""

# `DESCRIPTORS <fd> <check> <holder>`:
# writes to descriptor fd and prints the descriptors it holds open on check
# and on holder, as a JSON object of two lists.
DESCRIPTORS = r"""
import json, os, sys
os.write(int(sys.argv[1]), b"through the caller's descriptor")
files = {(found.st_dev, found.st_ino): name for name, found in zip(("check", "holder"), map(os.stat, sys.argv[2:]))}
held = {"check": [], "holder": []}
for name in os.listdir("/dev/fd"):
    try:
        found = os.fstat(int(name))
    except (OSError, ValueError):
        continue
    if (found.st_dev, found.st_ino) in files:
        held[files[found.st_dev, found.st_ino]].append(int(name))
print(json.dumps(held))
"""

TIMEOUT = 30
WAITING = "epc: waiting for the check of "
UPGRADE = "pipx upgrade epicycle"


class LauncherLockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-launcher-lock-test.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.cache = self.dir / "cache"
        self.check = self.cache / "lock" / "check"
        self.pids = self.dir / "pids"
        installed = self.dir / "bin"
        installed.mkdir()
        self.epc = installed / "epc"
        self.epc.write_text(
            '#!/bin/sh\n[ -z "${EPC_PIDS:-}" ] || echo "$$ $*" >>"$EPC_PIDS"\n'
            f"exec {shlex.quote(sys.executable)} -B -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); "
            f'from epicycle.launcher import main; sys.exit(main())\' {shlex.quote(str(ROOT / "lib"))} "$@"\n'
        )
        self.epc.chmod(0o755)
        self.probe_script = self.dir / "probe.py"
        self.probe_script.write_text(PROBE)
        self.env = dict(
            {k: v for k, v in ENV.items() if k != lock.MARKER},
            EPICYCLE_CACHE=str(self.cache),
            EPC_PIDS=str(self.pids),
            PATH=os.pathsep.join((str(installed), ENV["PATH"])),
        )
        self.processes = []
        self.releases = []
        self.addCleanup(self.stop_all)
        self.ws = self.dir / "ws"
        self.ws.mkdir()
        (self.ws / ".epicycle").mkdir()
        (self.ws / ".epicycle" / "v0.9.0").symlink_to(ROOT)
        self.repos = {}

    def stop_all(self) -> None:
        for release in self.releases:
            release.touch()
        for process in self.processes:
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def until(self, predicate: Callable[[], object], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.02)

    def probe(self, record: Path, status: int = 0) -> list[str]:
        return [
            sys.executable,
            "-B",
            str(self.probe_script),
            str(record),
            str(self.check),
            str(status),
        ]

    def records(self, record: Path) -> list[dict[str, Any]]:
        return (
            [json.loads(line) for line in record.read_text().splitlines()]
            if record.exists()
            else []
        )

    def run_epc(
        self,
        *args: object,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        epc: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(epc or self.epc), *map(str, args)],
            cwd=cwd or self.dir,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )

    def start(
        self,
        argv: Sequence[object],
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        name: str = "start",
    ) -> tuple[subprocess.Popen[bytes], Path]:
        """Returns (the process, its stderr file)."""
        err = self.dir / f"{name}-{len(self.processes)}.err"
        with open(err, "w") as stderr:
            process = subprocess.Popen(
                [str(a) for a in argv],
                cwd=cwd or self.dir,
                env=env or self.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
            )
        self.processes.append(process)
        return process, err

    def hold(self) -> tuple[subprocess.Popen[bytes], Path]:
        """Returns (the process, the release file)."""
        n = len(self.releases)
        started, release = self.dir / f"held-{n}", self.dir / f"release-{n}"
        self.releases.append(release)
        process, _ = self.start(
            [self.epc, "lock", "--", sys.executable, "-B", "-c", HOLD, started, release],
            name="hold",
        )
        self.until(started.exists, "the held turn")
        return process, release

    def waiting(self, err: Path) -> None:
        self.until(lambda: WAITING in err.read_text(), "the waiting line")

    def repo(self, name: str, config: Mapping[str, object] | str) -> Path:
        self.repos[name] = {"remotes": {"origin": f"https://example.invalid/{name}.git"}}
        (self.ws / "epicycle.json").write_text(
            json.dumps({"repos": self.repos, "version": "v0.9.0"})
        )
        path = self.ws / "main" / name
        path.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=path)
        (path / "epicycle.json").write_text(
            config if isinstance(config, str) else json.dumps(config)
        )
        git("add", "-A", cwd=path)
        git("commit", "-qm", "chore: start", cwd=path)
        for hook in hooks.NAMES:
            shim = path / ".git" / "hooks" / hook
            shim.write_text(f'#!/bin/sh\nexec epc hook {hook} "$@"\n')
            shim.chmod(0o755)
        return path

    def checked(self, record: Path, status: int = 0) -> dict[str, dict[str, str]]:
        return {"check": {"commit": shlex.join(self.probe(record, status))}}

    def stage(self, path: Path, text: str = "change") -> None:
        with open(path / "changes.txt", "a") as f:
            f.write(f"{text}\n")
        git("add", "changes.txt", cwd=path)

    def commit(
        self, path: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.stage(path)
        return subprocess.run(
            ["git", "commit", "-q", "-m", "test: change"],
            cwd=path,
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )

    def launcher_pid(self, hook: str = "pre-commit") -> list[int]:
        lines = self.pids.read_text().splitlines() if self.pids.exists() else []
        return [int(line.split()[0]) for line in lines if line.split()[1:] == ["hook", hook]]

    def assertFreeTurn(self) -> None:
        result = self.run_epc("lock", "--", "true")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual((self.cache / "lock" / "holder").read_text(), "")

    def test_epc_lock_runs_the_command_in_a_turn_and_returns_its_exit_status(self) -> None:
        record = self.dir / "record"
        result = self.run_epc("lock", "--", *self.probe(record, 3))
        self.assertEqual(result.returncode, 3, result.stderr)
        (found,) = self.records(record)
        pid, _, path = found["marker"].partition(":")
        self.assertTrue(found["held"])
        self.assertEqual(path, os.path.realpath(self.check))
        self.assertTrue(found["holder"].rstrip("\n").endswith(f", pid {pid}"), found["holder"])
        self.assertEqual(result.stderr, "")

    def test_epc_lock_runs_its_command_as_an_argument_list_with_no_shell(self) -> None:
        words = ["a b", "$HOME", "*", ";", "|", "`true`"]
        result = self.run_epc(
            "lock",
            "--",
            sys.executable,
            "-c",
            "import json, sys; print(json.dumps(sys.argv[1:]))",
            *words,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), words)

    def test_epc_lock_runs_outside_a_workspace_and_outside_a_checkout(self) -> None:
        plain = self.dir / "plain"
        plain.mkdir()
        checkout = self.dir / "checkout"
        checkout.mkdir()
        git("init", "-q", "-b", "main", cwd=checkout)
        for where in (plain, checkout):
            with self.subTest(where=where.name):
                record = self.dir / f"record-{where.name}"
                result = self.run_epc("lock", "--", *self.probe(record), cwd=where)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([found["held"] for found in self.records(record)], [True])

    def test_epc_lock_with_an_option_it_does_not_know_refuses_in_one_line_naming_pipx_upgrade_epicycle(
        self,
    ) -> None:
        for option in ("-x", "--fair", "--help"):
            with self.subTest(option=option):
                made = self.dir / f"made{option}"
                result = self.run_epc("lock", option, "--", "touch", made)
                self.assertEqual(result.returncode, 75)
                (line,) = result.stderr.splitlines()
                self.assertIn(option, line)
                self.assertIn("-h its one option", line)
                self.assertIn(UPGRADE, line)
                self.assertFalse(made.exists())

    def test_epc_lock_without_dashes_or_without_a_command_refuses_in_one_line_with_exit_status_75(
        self,
    ) -> None:
        made = self.dir / "made"
        for args in (["touch", made], ["--"], [], ["word", "--", "touch", made]):
            with self.subTest(args=args):
                result = self.run_epc("lock", *args)
                self.assertEqual(result.returncode, 75)
                (line,) = result.stderr.splitlines()
                self.assertTrue(line.startswith("epc lock: "), line)
                self.assertFalse(made.exists())

    def test_epc_lock_h_prints_the_launchers_usage_of_it_and_runs_no_command(self) -> None:
        made = self.dir / "made"
        for args in (["-h"], ["-h", "--", "touch", made]):
            with self.subTest(args=args):
                result = self.run_epc("lock", *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(
                    result.stdout.startswith("usage: epc lock [-h] -- <command> [<arguments>]\n")
                )
                self.assertFalse(made.exists())

    def test_epc_lock_passes_the_callers_open_descriptors_and_one_of_lock_check_at_10_or_above_to_its_command_and_none_of_holder(
        self,
    ) -> None:
        written = self.dir / "written"
        with open(written, "wb") as caller:
            fd = caller.fileno()
            result = subprocess.run(
                [
                    str(self.epc),
                    "lock",
                    "--",
                    sys.executable,
                    "-B",
                    "-c",
                    DESCRIPTORS,
                    str(fd),
                    str(self.check),
                    str(self.cache / "lock" / "holder"),
                ],
                pass_fds=(fd,),
                cwd=self.dir,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(written.read_text(), "through the caller's descriptor")
        held = json.loads(result.stdout)
        self.assertEqual(len(held["check"]), 1, held)
        self.assertGreaterEqual(held["check"][0], 10)
        self.assertEqual(held["holder"], [])

    def test_epc_lock_exits_127_for_a_command_it_cannot_find_and_126_for_one_it_cannot_run(
        self,
    ) -> None:
        plain = self.dir / "plain.txt"
        plain.write_text("text\n")
        file_last = dict(self.env, PATH=os.pathsep.join((self.env["PATH"], str(plain))))
        for where, command, status, env in (
            ("a missing path", self.dir / "missing", 127, None),
            ("a name missing on PATH", "epicycle-no-such-command", 127, None),
            (
                "a name missing on a PATH ending in a file",
                "epicycle-no-such-command",
                127,
                file_last,
            ),
            ("a file it cannot run", plain, 126, None),
            ("a folder", self.dir, 126, None),
        ):
            with self.subTest(command=where):
                result = self.run_epc("lock", "--", command, env=env)
                self.assertEqual(result.returncode, status, result.stderr)
                (line,) = result.stderr.splitlines()
                self.assertTrue(line.startswith(f"epc: cannot run {command}: "), line)
                self.assertFreeTurn()
        with self.subTest(command="an empty name"):
            result = self.run_epc("lock", "--", "")
            self.assertEqual((result.returncode, result.stderr), (75, f"{LOCK_TAKES}\n"))

    def test_epc_lock_whose_parent_exits_while_it_waits_runs_its_command_in_its_turn(self) -> None:
        holder, release = self.hold()
        record, pid_file = self.dir / "record", self.dir / "child"
        parent, err = self.start(
            [
                sys.executable,
                "-B",
                "-c",
                PARENT,
                pid_file,
                self.epc,
                "lock",
                "--",
                *self.probe(record),
            ]
        )
        self.waiting(err)
        parent.kill()
        parent.wait(timeout=TIMEOUT)
        time.sleep(0.3)
        release.touch()
        holder.wait(timeout=TIMEOUT)
        self.until(
            lambda: record.exists() and record.read_text().endswith("\n"),
            "the command of the orphaned take",
        )
        self.assertEqual([found["held"] for found in self.records(record)], [True])

    def test_epc_hook_pre_commit_in_a_checkout_holding_a_check_commit_runs_the_kits_hook_inside_a_turn(
        self,
    ) -> None:
        forms = {
            "check as a command": lambda command: {"check": command},
            "check.commit": lambda command: {"check": {"commit": command}},
        }
        for n, (form, config) in enumerate(forms.items()):
            with self.subTest(form=form):
                record = self.dir / f"record-{n}"
                app = self.repo(f"app{n}", config(shlex.join(self.probe(record))))
                self.pids.unlink(missing_ok=True)
                result = self.commit(app)
                self.assertEqual(result.returncode, 0, result.stderr)
                (found,) = self.records(record)
                (launcher,) = self.launcher_pid()
                self.assertTrue(found["held"])
                self.assertEqual(found["marker"], f"{launcher}:{os.path.realpath(self.check)}")
                self.assertRegex(
                    found["holder"],
                    r"^main in %s, since .+, pid %d\n$" % (re.escape(str(self.ws)), launcher),
                )
                self.assertFreeTurn()

    def test_a_commit_in_a_checkout_holding_a_check_commit_waits_while_another_turn_is_held_printing_the_waiting_line(
        self,
    ) -> None:
        record = self.dir / "record"
        app = self.repo("app", self.checked(record))
        head = git("rev-parse", "HEAD", cwd=app)
        holder, release = self.hold()
        self.stage(app)
        commit, err = self.start(
            ["git", "commit", "-q", "-m", "test: change"], cwd=app, name="commit"
        )
        self.waiting(err)
        time.sleep(0.5)
        self.assertFalse(record.exists())
        (line,) = [line for line in err.read_text().splitlines() if line.startswith("epc: ")]
        self.assertRegex(
            line,
            r"^%sno checkout in %s, since \d{4}-\d\d-\d\d \d\d:\d\d:\d\d, pid %d$"
            % (re.escape(WAITING), re.escape(str(self.dir)), holder.pid),
        )
        release.touch()
        self.assertEqual(commit.wait(timeout=TIMEOUT), 0, err.read_text())
        self.assertEqual([found["held"] for found in self.records(record)], [True])
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=app), head)

    def test_a_commit_killed_while_its_hook_waits_leaves_the_queue_and_its_hook_stays_unrun(
        self,
    ) -> None:
        record = self.dir / "record"
        app = self.repo("app", self.checked(record))
        head = git("rev-parse", "HEAD", cwd=app)
        holder, release = self.hold()
        self.stage(app)
        commit, err = self.start(
            ["git", "commit", "-q", "-m", "test: change"], cwd=app, name="commit"
        )
        self.waiting(err)
        (launcher,) = self.launcher_pid()
        commit.kill()
        commit.wait(timeout=TIMEOUT)
        self.until(lambda: ended(launcher), "the waiting launcher to end")
        release.touch()
        holder.wait(timeout=TIMEOUT)
        time.sleep(0.3)
        self.assertFalse(record.exists())
        self.assertEqual(git("rev-parse", "HEAD", cwd=app), head)
        self.assertFreeTurn()

    def test_a_commit_in_a_checkout_whose_epicycle_json_holds_no_check_commit_passes_while_another_turn_is_held(
        self,
    ) -> None:
        plain = self.repo("plain", {"checkout": {"setup": "true"}})
        self.hold()
        result = self.commit(plain)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(WAITING, result.stderr)
        self.assertIn("holds no check", result.stderr)

    def test_epc_hook_pre_commit_in_a_checkout_whose_epicycle_json_fails_to_read_takes_no_lock_and_the_kits_hook_reports_the_config(
        self,
    ) -> None:
        broken = self.repo("broken", '{"check": {"commit": "true"}')
        self.hold()
        result = self.run_epc("hook", "pre-commit", cwd=broken)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn(WAITING, result.stderr)
        (line,) = result.stderr.splitlines()
        self.assertRegex(line, r"^pre-commit: .*epicycle\.json")

    def test_every_hook_but_pre_commit_runs_while_another_turn_is_held(self) -> None:
        app = self.repo("app", {"check": "true"})
        message = self.dir / "message"
        message.write_text("test: change\n")
        zero = "0" * 40
        arguments = {
            "commit-msg": [message],
            "pre-push": ["origin", "https://example.invalid/app.git"],
            "post-checkout": [zero, zero, "1"],
            "post-commit": [],
            "post-merge": ["0"],
        }
        self.assertEqual(sorted(arguments), sorted(set(hooks.NAMES) - {"pre-commit"}))
        self.hold()
        for name, args in arguments.items():
            with self.subTest(hook=name):
                result = self.run_epc("hook", name, *args, cwd=app)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(WAITING, result.stderr)

    def test_the_hooks_exit_status_is_the_commits_a_failing_check_refuses_the_commit_and_frees_the_lock(
        self,
    ) -> None:
        record = self.dir / "record"
        app = self.repo("app", self.checked(record, 1))
        head = git("rev-parse", "HEAD", cwd=app)
        result = self.commit(app)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([found["held"] for found in self.records(record)], [True])
        self.assertEqual(git("rev-parse", "HEAD", cwd=app), head)
        self.assertFreeTurn()

    def test_a_commit_refused_by_the_lock_prints_the_refusals_one_line_and_makes_no_commit(
        self,
    ) -> None:
        record = self.dir / "record"
        app = self.repo("app", self.checked(record))
        head = git("rev-parse", "HEAD", cwd=app)
        blocked = self.dir / "a-file"
        blocked.write_text("")
        result = self.commit(app, env=dict(self.env, EPICYCLE_CACHE=str(blocked / "cache")))
        self.assertNotEqual(result.returncode, 0)
        (line,) = result.stderr.splitlines()
        self.assertRegex(
            line,
            r"^epc: cannot write .*; allow writes to %s$"
            % re.escape(str(blocked / "cache" / "lock")),
        )
        self.assertFalse(record.exists())
        self.assertEqual(git("rev-parse", "HEAD", cwd=app), head)

    def test_a_check_that_commits_through_the_hooks_runs_the_inner_hook_inside_its_turn(
        self,
    ) -> None:
        record = self.dir / "record"
        inner = self.repo("inner", self.checked(record))
        inner_head = git("rev-parse", "HEAD", cwd=inner)
        commit_inner = (
            f"cd {shlex.quote(str(inner))} && echo inner >>changes.txt && git add changes.txt && "
            "git commit -q -m 'test: inner change'"
        )
        outer = self.repo("outer", {"check": {"commit": commit_inner}})
        result = self.commit(outer)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(WAITING, result.stderr)
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=inner), inner_head)
        outer_launcher, _ = self.launcher_pid()
        (found,) = self.records(record)
        self.assertTrue(found["held"])
        self.assertEqual(found["marker"], f"{outer_launcher}:{os.path.realpath(self.check)}")

    def test_the_kits_bin_epc_lock_refuses_in_one_line_naming_pipx_upgrade_epicycle_with_exit_status_75(
        self,
    ) -> None:
        made = self.dir / "made"
        result = subprocess.run(
            [sys.executable, "-B", str(EPC), "lock", "--", "touch", str(made)],
            cwd=self.dir,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        self.assertEqual(result.returncode, 75)
        self.assertEqual(
            result.stderr,
            "epc lock: the installed epc holds no check lock; run `pipx upgrade epicycle`\n",
        )
        self.assertFalse(made.exists())

    def test_tests_bin_epc_lock_runs_its_command_in_a_turn_of_the_working_trees_launcher(
        self,
    ) -> None:
        record = self.dir / "record"
        result = self.run_epc("lock", "--", *self.probe(record), epc=KIT_BIN / "epc")
        self.assertEqual(result.returncode, 0, result.stderr)
        (found,) = self.records(record)
        self.assertTrue(found["held"])
        self.assertTrue(found["marker"].endswith(f":{os.path.realpath(self.check)}"))
        usage = self.run_epc("lock", "-h", epc=KIT_BIN / "epc")
        self.assertTrue(usage.stdout.startswith("usage: epc lock "), usage.stdout)


def ended(pid: int) -> bool:
    """A zombie awaiting its reaper counts as gone."""
    if os.path.isdir("/proc/self"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                stat = f.read().decode("utf-8", "replace")
        except OSError:
            return True
        state = stat[stat.rindex(")") + 2 :]
    else:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
    return not state or state.startswith("Z")


if __name__ == "__main__":
    unittest.main()
