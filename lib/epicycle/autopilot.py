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
from . import history
from . import items
from . import launcher
from . import layout
from . import provider
from . import steps
from . import style
from . import tracking
from . import watch
from .git import Failure
from .git import run_git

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
# What the last output showed the orchestrator, one key a line (Autopilot.shown).
SHOWN = "autopilot.shown"
# What a line of `epc sync` stands under in SHOWN.
SYNCED = "epc sync: "
# A line that opens with an item (owner/repo#<n>) or a branch (<type>/<slug>),
# a colon or a space after it.
OPENING = re.compile(r"^(?!epc:)([A-Za-z0-9][\w.-]*(?:/[\w.-]+)+(?:#\d+)?)(?=[:\s])")
# The plan in a row that an unread origin stops and that ends the run.
LAST_UNREAD = 3
# The host's seconds after its run at which a failed step is due to run again.
RETRY_SECONDS = 600
# The limit of each git read of read_branch_tips, shorter than a fetch's: the autopilot polls.
READ_SECONDS = 30
# What read_branch_tips leaves out: the commit of a task branch, the HEAD line of a worktree.
TASK_COMMITS = re.compile(r"^[0-9a-f]+(?=\trefs/heads/task/)|^HEAD .*\n", re.MULTILINE)


class Stop(Exception):
    """SIGTERM, SIGHUP or SIGINT arrived, or a plan met a refusal that no retry clears."""


@contextlib.contextmanager
def alone(root: str | Path) -> Generator[None]:
    """Holds the workspace's autopilot lock; refuses where another autopilot holds it."""
    folder = Path(root) / layout.LOCAL
    folder.mkdir(exist_ok=True)
    with open(folder / LOCK, "a") as handle:
        while not try_flock(handle, fcntl.LOCK_EX):
            if not try_flock(handle, fcntl.LOCK_SH):
                raise Failure("an autopilot runs in this workspace already; run `epc watch`")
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
    lines = [moment, *(f"{repo} {bound}" for repo, bound in upstreams.items())]
    replace(root, SINCE, "".join(f"{line}\n" for line in lines))


def kept_shown(root: str | Path) -> set[str]:
    """What SHOWN has; empty where it is missing or unreadable."""
    try:
        return set((Path(root) / layout.LOCAL / SHOWN).read_text(encoding="utf-8").splitlines())
    except (OSError, ValueError):
        return set()


def replace(root: str | Path, name: str, text: str) -> None:
    path = Path(root) / layout.LOCAL / name
    new = path.with_name(f"{name}.new")
    new.write_text(text, encoding="utf-8")
    os.replace(new, path)


def failed(command: str) -> str:
    """How the `failed` line of command starts."""
    return f"failed `{command}`: "


def error_of(stderr: str, code: int) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else f"exited {code}"


def key_of(step: steps.Step) -> str:
    """What a step for the orchestrator stands under in SHOWN.
    A note's text changes with each step taken, and so can the epic of a task that can start."""
    if step.kind == steps.NOTE:
        return step.item
    return f"{step.item}: can start" if step.kind == steps.START else step.line()


class Autopilot:
    """The loop over a Watch and the plan of steps.due.

    The run ends once `epc next` would show a step that the last output did not show.

    shown              what the last output or this run showed: the key of each step (key_of),
                       the `failed` line of each command still due,
                       and SYNCED with each line of the last sync, the times left out
    lines              the `failed` lines and sync lines of shown, with those this run found
    last_reason        command -> the reason of its last run, for each command still due
    retry_at           command -> the host's time at which last_reason forgets it,
                       for each failed command still due
    held_lines         the lines a step printed, held until the plan after it
    held_failure       the last step and its `failed` line, held until the plan after it says
                       whether the step is still due for the same reason; else None
    branch_tips        what read_branch_tips gave at the last plan; None where it went unread
    unpassed_branches  the default branches and the heads of ready PRs and waiting drafts whose
                       checks the last plan read as pending or failed (steps.broken, steps.judged)
    plan_times         the host's times at which to plan again though nothing changed (steps.due)
    retry_wait         the seconds the host asked to wait before the next read; 0 for none
    unread_plans       how many plans an unread origin stopped since the last one that succeeded
    process            the step's process while it runs, else None
    early_signal       a signal that came before the step's process stood, else None

    Its flags:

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
        self.last_reason, self.held_lines = {}, []
        self.retry_at: dict[str, str] = {}
        self.shown: set[str] = set()
        self.lines: set[str] = set()
        self.unpassed_branches, self.plan_times = [], []
        self.held_failure: tuple[steps.Step, str] | None = None
        self.retry_wait = 0.0
        self.unread_plans = 0
        self.branch_tips = self.process = self.early_signal = None
        self.has_news = False
        self.step_running = self.signal_came = self.ignore_signals = False

    @property
    def watch(self) -> Watch:
        assert self.waiter.watch is not None
        return self.waiter.watch

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def relay(self, line: str, key: str) -> None:
        """Prints a line for the orchestrator unless it was shown."""
        key = re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z", "", key)  # The end of a limit moves.
        self.lines.add(key)
        if key not in self.shown:
            # A signal between the two prints the line twice rather than never.
            self.say(line)
            self.shown.add(key)
            self.has_news = True

    def left(self, found: list[steps.Step]) -> set[str]:
        """What stands for the orchestrator beside the plan found, as in shown."""
        still = (SYNCED, *(failed(step.command()) for step in found))
        lines = {line for line in self.lines if line.startswith(still)}
        return lines | {key_of(step) for step in found if step.for_orchestrator}

    def keep(self, shown: set[str]) -> None:
        self.shown = shown
        replace(self.ws.root, SHOWN, "".join(f"{key}\n" for key in sorted(shown)))

    def settle(self, found: list[steps.Step]) -> None:
        """Compares a plan without a step to run with what was shown."""
        left = self.left(found)
        self.lines &= left
        self.has_news = self.has_news or not left <= self.shown
        if not self.has_news:
            self.keep(left)

    def report(self, lines: Sequence[str]) -> None:
        """Prints the watch's lines, which end the run, then keeps how far they reach."""
        for line in lines:
            self.say(line)
        assert self.watch.window is not None
        bounds = {upstream.repo: upstream.bound for upstream in self.watch.upstreams}
        keep_since(self.ws.root, self.watch.window, bounds)
        self.has_news = self.has_news or bool(lines)

    def read_branch_tips(self) -> str:
        """The branch tips of each primary and of its origin, and the head of an upstream,
        as one text; a read that fails counts as its error.
        Of a task branch it has the name alone, as a commit there makes no step due."""
        found = []
        for repo in sorted(self.ws.repos):
            primary = layout.path(self.ws, repo)
            if not (primary / ".git").is_dir():
                continue
            upstream = tracking.upstream_of(self.ws, repo) is not None
            for command in (
                ["for-each-ref", "--format=%(objectname)%09%(refname)", "refs/heads"],
                ["worktree", "list", "--porcelain"],
                ["ls-remote", "--heads", "origin"],
                *([["ls-remote", "--symref", config.UPSTREAM, "HEAD"]] if upstream else []),
            ):
                try:
                    run = run_git(command, primary, limited=READ_SECONDS)
                    tips = TASK_COMMITS.sub("", run.stdout)
                    found.append(f"{repo}\n{tips}{run.returncode}")
                except Failure:
                    found.append(f"{repo}\ntimed out")
        return "\n".join(found)

    def plan(self) -> list[steps.Step] | None:
        """The due steps; None where the host or origin went unread, noted once.
        A lasting refusal of the host, a 401, a refusal of the workspace
        or an origin unread LAST_UNREAD times goes out as a line and stops the run."""
        self.branch_tips = self.read_branch_tips()
        self.unpassed_branches, self.plan_times = [], []
        reading = steps.Reading(self.ws)
        try:
            found = steps.due(self.ws, self.unpassed_branches, self.plan_times, reading)
        except Failure as error:
            host = error.error if isinstance(error, history.Unread) else None
            if host is not None:
                ends = host.lasting or host.status == 401
            else:
                self.unread_plans += 1
                ends = self.unread_plans == LAST_UNREAD
            if ends or not isinstance(error, history.Unread):
                self.say(f"epc autopilot: {error}")
                raise Stop from None
            self.branch_tips = None
            self.retry_wait = host.wait if host else 0.0
            # The autopilot reads again by itself.
            self.waiter.retrying(error.cause, host)
            return None
        for line in reading.behind:
            self.waiter.retrying(line, None)
        self.retry_wait = 0.0
        self.unread_plans = 0
        return found

    def print_done(self, found: list[steps.Step]) -> None:
        """Prints the lines held, and the failure held unless no due step stands for it."""
        if self.held_failure is not None:
            step, line = self.held_failure
            due = [
                other.reason
                for other in found
                if other.command() == step.command() and not other.for_orchestrator
            ]
            # Work a sync left undone is due again, or another process did it.
            # Another step may be done but for its follow-up, which no plan names.
            if step.reason not in due if due else step.kind == steps.SYNC:
                print(line, file=self.err)
                self.held_failure = None
        self.print_held(found)

    def print_held(self, found: Sequence[steps.Step] = ()) -> None:
        """Prints the lines and the failure held, without a line that the last output showed
        or that a step of the plan found shows."""
        planned = {key_of(step) for step in found if step.for_orchestrator}
        for line in self.held_lines:
            if line not in planned | self.shown:
                self.relay(line, SYNCED + line)
        if self.held_failure is not None:
            _, line = self.held_failure
            self.relay(line, line)
        self.held_lines, self.held_failure = [], None

    def runnable(self, found: list[steps.Step]) -> steps.Step | None:
        """The first step to run.
        A clean merge waits while there is news or a step holds it back (Step.holds).
        A failed step holds back only its own command."""
        waits = self.has_news or any(step.holds for step in found)
        for step in found:
            if step.for_orchestrator or self.last_reason.get(step.command()) == step.reason:
                continue
            if step.kind == steps.CLEAN and waits:
                continue
            return step
        return None

    def forget(self, found: list[steps.Step]) -> None:
        """Drops each command that found lacks, and each failed one whose wait is over;
        plan_times gets the end of each other wait."""
        now = self.watch.host_time(self.watch.session.now)
        kept = {step.command() for step in found}
        kept -= {command for command, at in self.retry_at.items() if at <= now}
        self.last_reason = {c: reason for c, reason in self.last_reason.items() if c in kept}
        self.retry_at = {c: at for c, at in self.retry_at.items() if c in kept}
        self.plan_times += self.retry_at.values()

    def run_due_steps(self) -> None:
        """Plans and runs steps until none is due that needs no judgement."""
        polled = False  # Whether the poll ahead of the next clean merge ran.
        while True:
            found = self.plan()
            if found is None:
                self.print_held()
                return
            self.forget(found)
            self.print_done(found)
            step = self.runnable(found)
            if step is None:
                self.settle(found)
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
        self.retry_at.pop(command, None)
        started = time.monotonic()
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
            if proc.returncode:
                # The watch's last read is from before the step.
                wait = RETRY_SECONDS + int(time.monotonic() - started)
                now = self.watch.host_time(self.watch.session.now)
                self.retry_at[command] = watch.shifted(now, wait)
            self.read(step, stdout, stderr, proc.returncode)
        finally:
            self.process, self.step_running = None, False
        if self.signal_came:
            self.held_failure = None  # The signal ended the step, which the next run finds due.
            raise Stop

    def read(self, step: steps.Step, stdout: str, stderr: str, code: int) -> None:
        """Holds the step's lines for the orchestrator; the rest of its output goes to stderr."""
        for line in stdout.splitlines():
            if step.kind == steps.SYNC and OPENING.match(line):
                self.held_lines.append(line)
            else:
                print(line, file=self.err)
        print(stderr, end="", file=self.err)
        # A sync that failed can lack lines that still hold.
        over = (failed(step.command()), *([SYNCED] if step.kind == steps.SYNC and not code else []))
        self.lines = {line for line in self.lines if not line.startswith(over)}
        if code == 0:
            self.say(f"ran `{step.command()}`: {step.reason}")
            # The watch can have no line for what the full check says.
            if step.args[:2] == ["pr", "draft"]:
                self.has_news = True
        else:
            self.held_failure = step, failed(step.command()) + error_of(stderr, code)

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
        """Whether an unpassed branch has a new head or verdict, which the watch can miss."""
        for read, was in self.unpassed_branches:
            found = self.waiter.attempt(read)
            if found is None or (found.head, found.verdict) != (was.head, was.verdict):
                return True
        return False

    def plan_due(self) -> bool:
        """Whether the host's time passed the next of plan_times."""
        return bool(self.plan_times) and (self.watch.session.now or "") >= min(self.plan_times)

    def run(self) -> None:
        self.shown = kept_shown(self.ws.root)
        self.lines = {line for line in self.shown if line.startswith((SYNCED, "failed `"))}
        since, bounds = kept_since(self.ws.root)
        lines = self.waiter.open(None, since, str(self.ws.root), bounds)
        self.report(lines)
        self.run_due_steps()
        while not self.has_news:
            self.waiter.pause(self.retry_wait)
            lines = self.waiter.attempt(self.watch.poll)
            self.report(lines)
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
    """The exit status: 0 once the orchestrator has something to do, or after a signal;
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
    numbers = [signal.SIGTERM, signal.SIGINT]
    # nohup ignores it, so that the run outlives its terminal.
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        numbers.append(signal.SIGHUP)
    held = {number: signal.signal(number, pilot.signalled) for number in numbers}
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
    except Stop:
        if pilot.waiter.watch is None or pilot.waiter.watch.window is None:
            pilot.say("stopped before the watch began; run `epc autopilot` again")
        return 0
    except (watch.Failure, items.Failure, provider.HostError) as error:
        line: Exception = error
        with contextlib.suppress(Failure, config.ConfigError, provider.HostError):
            line = steps.refused_repo(steps.Reading(ws)) or error
        style.emit(f"epc autopilot: {line}", style.FAILED, err)
        return 1
    finally:
        for number, handler in held.items():
            signal.signal(number, handler)
    found = steps.show(root, out)
    out.flush()
    # Kept last, so that the next run shows again what a killed one did not print.
    pilot.keep(pilot.left(found))
    return 0
