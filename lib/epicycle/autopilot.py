"""`epc autopilot`: runs the due judgement-free steps; exits once the orchestrator has a task."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING
from typing import TextIO

from . import config
from . import doctor
from . import items
from . import launcher
from . import layout
from . import provider
from . import steps
from . import style
from . import tracking
from . import watch
from . import worktree
from .git import Failure

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator
    from collections.abc import Mapping
    from collections.abc import Sequence
    from types import FrameType

    from .watch import Waiter
    from .watch import Watch

LOCK = "autopilot.lock"
# The end of the window whose lines were printed, which the next run reads on from,
# then a line `<owner>/<repo> <time>` for each upstream, whose own end can be earlier.
SINCE = "autopilot.since"
# Seconds between two reads of the limits on the agents' login.
LIMITS_INTERVAL = 3600
# A line that opens with an item (owner/repo#<n>) or a branch (<type>/<slug>),
# a colon or a space after it.
OPENING = re.compile(r"^(?!epc:)([A-Za-z0-9][\w.-]*(?:/[\w.-]+)+(?:#\d+)?)(?=[:\s])")


class Stop(Exception):
    """SIGTERM or SIGINT arrived."""


@contextlib.contextmanager
def alone(root: str | Path) -> Generator[None]:
    """Holds the workspace's autopilot lock; refuses where another autopilot holds it."""
    folder = Path(root) / layout.LOCAL
    folder.mkdir(exist_ok=True)
    with open(folder / LOCK, "a") as handle:
        while not try_flock(handle, fcntl.LOCK_EX):
            if not try_flock(handle, fcntl.LOCK_SH):
                raise Failure(
                    "an autopilot runs in this workspace already; "
                    "run `epc watch` to wait on the host"
                )
            # Only running() holds it shared, for a moment.
            fcntl.flock(handle, fcntl.LOCK_UN)
            time.sleep(0.01)
        yield


def try_flock(handle: TextIO, kind: int) -> bool:
    """Whether the lock of kind is taken without waiting; False where another holds it."""
    try:
        fcntl.flock(handle, kind | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as error:
        raise Failure(
            f"cannot lock {handle.name}: {error.strerror}; "
            "keep the workspace on a local file system"
        ) from None
    return True


def running(root: str | Path) -> bool:
    """Whether an autopilot runs in the workspace at root. Creates no file."""
    try:
        with open(Path(root) / layout.LOCAL / LOCK) as handle:
            return not try_flock(handle, fcntl.LOCK_SH)
    except FileNotFoundError:
        return False


def kept_since(root: str | Path) -> tuple[str | None, dict[str, str]]:
    """(the time the last run read to, that of each upstream by owner/repo); None without one."""
    try:
        text = (Path(root) / layout.LOCAL / SINCE).read_text(encoding="utf-8")
        first, *upstreams = text.strip().splitlines()
        since = watch.stamp(first)
    except (FileNotFoundError, ValueError):
        return None, {}
    bounds = {}
    for line in upstreams:
        with contextlib.suppress(ValueError):
            repo, moment = line.split()
            bounds[repo] = watch.stamp(moment)
    return since, bounds


def keep_since(root: str | Path, moment: str, upstreams: Mapping[str, str]) -> None:
    """Only the holder of the autopilot's lock calls it."""
    path = Path(root) / layout.LOCAL / SINCE
    new = path.with_name(f"{SINCE}.new")
    lines = [moment, *(f"{repo} {bound}" for repo, bound in upstreams.items())]
    new.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    os.replace(new, path)


def error_of(stderr: str, code: int) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else f"exited {code}"


class Autopilot:
    """The loop over a Watch and the plan of steps.due.

    standing           line -> its item or branch, for each line printed whose item is still due;
                       a note stands under its item, since its text changes with each step taken
    failures           command -> the `failed` line printed for it, for each command still due
    relayed            the lines of steps' output printed in this run
    last_reason        command -> the reason of its last run, for each command still due
    held_lines         the lines a step printed, held until the plan after it
    held_failure       the last step and its `failed` line, held until the plan after it says
                       whether the step is still due for the same reason; else None
    branch_tips        what read_branch_tips gave at the last plan; None where it went unread
    unpassed_branches  the default branches whose checks the last plan read as pending or failed
                       (steps.broken)
    plan_times         the host's times at which to plan again though nothing changed (steps.due)
    missing_limits     (repo, style.Finding.subject) of each limit on the agents' login
                       that was missing at the last read;
                       apart from standing, so that none holds back a merge
    limits_due         the host's time to read the limits again
    retry_wait         the seconds the host asked to wait before the next read; 0 for none
    process            the step's process while it runs, else None
    early_signal       a signal that came before the step's process stood, else None

    Its flags:

    caught_up       whether the run is past its first round of due steps;
                    from then on a new line ends it
    has_news        whether something new came for the orchestrator:
                    the run ends once no step is left to run, and starts no clean merge
    step_running    whether a step runs: a signal goes to it, and the run stops after it
    signal_came     whether a signal came
    ignore_signals  whether the run prints its last lines, which no signal stops
    """

    def __init__(
        self, ws: layout.Workspace, waiter: Waiter, out: TextIO, err: TextIO, epc: list[str]
    ) -> None:
        self.ws, self.waiter, self.out, self.err, self.epc = ws, waiter, out, err, epc
        self.standing, self.last_reason, self.held_lines, self.relayed = {}, {}, [], set()
        self.failures: dict[str, str] = {}
        self.unpassed_branches, self.plan_times = [], []
        self.held_failure: tuple[steps.Step, str] | None = None
        self.missing_limits: set[tuple[str | None, str | None]] = set()
        self.limits_due = ""
        self.retry_wait = 0.0
        self.branch_tips = self.process = self.early_signal = None
        self.caught_up = self.has_news = False
        self.step_running = self.signal_came = self.ignore_signals = False

    @property
    def watch(self) -> Watch:
        assert self.waiter.watch is not None
        return self.waiter.watch

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def notice(self, item: str, line: str, known: str | None = None) -> None:
        """Prints a line for the orchestrator once; one not due at the start ends the run.
        known: what the line stands under, else the line itself."""
        known = known or line
        if known in self.standing:
            return
        # A signal between the two prints the line twice rather than never.
        self.say(line)
        self.standing[known] = item
        self.has_news = self.has_news or self.caught_up

    def report(self, lines: Sequence[str]) -> None:
        """Prints the watch's lines, which end the run, then keeps how far they reach."""
        for line in lines:
            self.say(line)
        assert self.watch.window is not None
        bounds = {upstream.repo: upstream.bound for upstream in self.watch.upstreams}
        keep_since(self.ws.root, self.watch.window, bounds)
        self.has_news = self.has_news or bool(lines)

    def host_time(self) -> str:
        return self.watch.host_time(self.watch.session.now)

    def read_limits(self) -> None:
        """Prints each limit on the agents' login that was not missing at the last read;
        after the start that ends the run.
        A read that fails goes to stderr, and leaves each limit known as missing so."""
        self.limits_due = watch.shifted(self.host_time(), LIMITS_INTERVAL)
        unread, missing = False, set()
        for finding in doctor.limits(self.ws):
            if finding.kind != style.FAILED:
                continue
            if finding.limit == style.UNREAD:
                print(f"epc autopilot: {doctor.named(finding)}", file=self.err)
                unread = True
                continue
            limit = (finding.repo, finding.subject)
            missing.add(limit)
            if limit not in self.missing_limits:
                # A line with a command says itself who has to run it.
                whose = "" if finding.command else "for the user: "
                self.say(f"{whose}{doctor.named(finding)}")
                self.has_news = self.has_news or self.caught_up
        self.missing_limits = missing | (self.missing_limits if unread else set())

    def read_branch_tips(self) -> str:
        """The branch tips of each primary and of its origin, and the head of an upstream,
        as one text; a read that fails counts as its error."""
        found = []
        for repo in sorted(self.ws.repos):
            primary = layout.path(self.ws, repo)
            if not (primary / ".git").is_dir():
                continue
            upstream = tracking.upstream_of(self.ws, repo) is not None
            for command in (
                ["for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"],
                ["worktree", "list", "--porcelain"],
                ["ls-remote", "--heads", "origin"],
                *([["ls-remote", "--symref", config.UPSTREAM, "HEAD"]] if upstream else []),
            ):
                try:
                    run = subprocess.run(
                        ["git", *command],
                        cwd=primary,
                        capture_output=True,
                        text=True,
                        env=dict(config.project_env(), GIT_TERMINAL_PROMPT="0"),
                        timeout=30,
                    )
                    found.append(f"{repo}\n{run.stdout}{run.returncode}")
                except subprocess.TimeoutExpired:
                    found.append(f"{repo}\ntimed out")
        return "\n".join(found)

    def plan(self) -> list[steps.Step] | None:
        """The due steps; None where the host or origin went unread, noted once,
        or where a refused token, a 403 without a limit or a refusal of the workspace
        went out as a line that ends the run."""
        self.branch_tips = self.read_branch_tips()
        self.unpassed_branches, self.plan_times = [], []
        reading = steps.Reading(self.ws)
        try:
            found = steps.due(self.ws, self.unpassed_branches, self.plan_times, reading)
        except Failure as error:
            host = error.error if isinstance(error, worktree.Unread) else None
            ends = host is not None and host.status in (401, 403) and not host.limited
            if ends or not isinstance(error, worktree.Unread):
                self.report([f"epc autopilot: {error}"])
                return None
            self.branch_tips = None
            self.retry_wait = host.wait if host else 0.0
            # The autopilot reads again by itself.
            self.waiter.retrying(str(error).removesuffix("; run `epc next` again"), host)
            return None
        for line in reading.behind:
            self.waiter.retrying(line, None)
        self.retry_wait = 0.0
        return found

    def forget_done(self, found: list[steps.Step]) -> None:
        items_of = {step.item for step in found}
        commands = {step.command() for step in found}
        self.standing = {line: item for line, item in self.standing.items() if item in items_of}
        self.last_reason = {
            command: reason for command, reason in self.last_reason.items() if command in commands
        }
        self.failures = {
            command: line for command, line in self.failures.items() if command in commands
        }

    def print_due(self, found: list[steps.Step]) -> None:
        """Prints the lines held and the failure held that no due step stands for,
        then each step left."""
        if self.held_failure is not None:
            failed, line = self.held_failure
            due = [
                step.reason
                for step in found
                if step.command() == failed.command() and not step.for_orchestrator
            ]
            # Work a sync left undone is due again, or another process did it.
            # Another step may be done but for its follow-up, which no plan names.
            if failed.reason not in due if due else failed.kind == steps.SYNC:
                print(line, file=self.err)
                self.held_failure = None
        self.print_held()
        for step in found:
            if step.for_orchestrator and (step.none_in_progress or step.kind != steps.START):
                known = step.item if step.kind == steps.NOTE else None
                self.notice(step.item, step.line(), known)

    def print_held(self) -> None:
        """Prints the lines and the failure held."""
        for line, item in self.held_lines:
            if line not in self.relayed:
                self.notice(item, line)
                self.relayed.add(line)
        if self.held_failure is not None:
            failed, line = self.held_failure
            command = failed.command()
            if self.failures.get(command) != line:
                self.say(line)
                self.failures[command] = line
                self.has_news = self.has_news or self.caught_up
        self.held_lines, self.held_failure = [], None

    def runnable(self, found: list[steps.Step]) -> steps.Step | None:
        """The first step to run.
        A clean merge waits while a printed line stands, except that of a failed default branch,
        of a note, of a task that can start or of a failed step:
        a failure holds back only its own command."""
        aside = {
            step.item for step in found if step.kind in (steps.BROKEN, steps.NOTE, steps.START)
        }
        for step in found:
            if step.for_orchestrator or self.last_reason.get(step.command()) == step.reason:
                continue
            if step.kind == steps.CLEAN and (self.has_news or set(self.standing.values()) - aside):
                continue
            return step
        return None

    def run_due_steps(self) -> None:
        """Plans and runs steps until none is due that needs no judgement."""
        polled = False  # Whether the poll ahead of the next clean merge ran.
        while True:
            found = self.plan()
            if found is None:
                self.print_held()
                return
            self.forget_done(found)
            self.print_due(found)
            step = self.runnable(found)
            if step is None:
                return
            if step.kind == steps.CLEAN and not polled:
                polled = True
                lines = self.waiter.attempt(self.watch.poll)
                self.report(lines)
                if lines or self.watch.changed:
                    continue
            self.execute(step)
            polled = False

    def execute(self, step: steps.Step) -> None:
        command = step.command()
        self.last_reason[command] = step.reason
        self.step_running, self.early_signal = True, None
        try:
            proc = subprocess.Popen(
                [*self.epc, *step.args],
                cwd=self.ws.root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            self.process = proc
            if self.early_signal is not None:
                proc.send_signal(self.early_signal)
            stdout, stderr = proc.communicate()
            self.read(step, stdout, stderr, proc.returncode)
        finally:
            self.process, self.step_running = None, False
        if self.signal_came:
            self.held_failure = None  # The signal ended the step, which the next run finds due.
            raise Stop

    def read(self, step: steps.Step, stdout: str, stderr: str, code: int) -> None:
        """Holds the step's lines for the orchestrator; the rest of its output goes to stderr."""
        for line in stdout.splitlines():
            opening = OPENING.match(line) if step.kind == steps.SYNC else None
            if opening:
                self.held_lines.append((line, opening.group(1)))
            else:
                print(line, file=self.err)
        print(stderr, end="", file=self.err)
        if code == 0:
            self.say(f"ran `{step.command()}`: {step.reason}")
        else:
            self.held_failure = step, f"failed `{step.command()}`: {error_of(stderr, code)}"

    def signalled(self, number: int, frame: FrameType | None) -> None:
        if self.ignore_signals:
            return
        self.signal_came = True
        if not self.step_running:
            self.ignore_signals = True
            raise Stop
        if self.process is None:
            self.early_signal = number
        elif self.process.poll() is None:
            self.process.send_signal(number)

    def branches_moved(self) -> bool:
        return self.branch_tips is None or self.read_branch_tips() != self.branch_tips

    def checks_changed(self) -> bool:
        """Whether an unpassed default branch has a new head or verdict; no watch reports one."""
        for session, repo, branch, was in self.unpassed_branches:
            found = self.waiter.attempt(session.branch_checks, repo, branch)
            if found is None or (found.head, found.verdict) != (was.head, was.verdict):
                return True
        return False

    def plan_due(self) -> bool:
        """Whether the host's time passed the next of plan_times."""
        return bool(self.plan_times) and (self.watch.session.now or "") >= min(self.plan_times)

    def run(self) -> None:
        since, bounds = kept_since(self.ws.root)
        lines = self.waiter.open(None, since, str(self.ws.root), bounds)
        self.report(lines)
        self.read_limits()
        self.run_due_steps()
        self.caught_up = True
        while not self.has_news:
            self.waiter.pause(self.retry_wait)
            lines = self.waiter.attempt(self.watch.poll)
            self.report(lines)
            if self.host_time() >= self.limits_due:
                self.read_limits()
            if (
                lines
                or self.watch.changed
                or self.plan_due()
                or self.branches_moved()
                or self.checks_changed()
            ):
                self.run_due_steps()


def main(
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    sleep: Callable[[float], object] = time.sleep,
    epc: list[str] | None = None,
    built: Callable[[Autopilot], object] | None = None,
) -> int:
    """The exit status: 0 once the orchestrator has something to do,
    1 where the host refuses the watch.
    epc: the command prefix of each step; built receives the Autopilot."""
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    if epc is None:
        epc = launcher.epc_argv()
    ws = config.load_workspace(root)
    os.chdir(root)
    pilot = Autopilot(ws, watch.Waiter("epc autopilot", err, sleep), out, err, epc)
    if built is not None:
        built(pilot)
    held = {
        number: signal.signal(number, pilot.signalled) for number in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        # Every way out of the run prints what it holds;
        # a signal before ignore_signals is set is one more way out.
        try:
            try:
                with alone(root):
                    pilot.run()
            finally:
                pilot.ignore_signals = True
        finally:
            pilot.print_held()
        return 0
    except Stop:
        if pilot.waiter.watch is None or pilot.waiter.watch.window is None:
            pilot.say("stopped before the watch began; run `epc autopilot` again")
        return 0
    except (watch.Failure, items.Failure, provider.HostError) as error:
        style.emit(f"epc autopilot: {error}", style.FAILED, err)
        return 1
    finally:
        for number, handler in held.items():
            signal.signal(number, handler)
