"""`epc autopilot`: runs the due judgement-free steps; exits once the orchestrator has a task."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING
from typing import TextIO

from . import config
from . import items
from . import launcher
from . import layout
from . import provider
from . import steps
from . import style
from . import watch
from . import worktree
from .git import Failure

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator
    from collections.abc import Sequence
    from types import FrameType

    from .watch import Waiter
    from .watch import Watch

LOCK = "autopilot.lock"
# A line that opens with an item (owner/repo#<n>) or a branch (<type>/<slug>),
# a colon or a space after it.
OPENING = re.compile(r"^(?!epc:)([A-Za-z0-9][\w.-]*(?:/[\w.-]+)+(?:#\d+)?)(?=[:\s])")
RUN = re.compile(r"run `([^`]*)`")
# An epic's close or reopen, the lines of its own step that stay.
EPIC_NOTICE = re.compile(r"^\S+ (?:closed|reopened):")


class Stop(Exception):
    """SIGTERM or SIGINT arrived."""


@contextlib.contextmanager
def alone(root: str | Path) -> Generator[None]:
    """Holds the workspace's autopilot lock; refuses where another autopilot holds it."""
    folder = Path(root) / layout.VERSIONS
    folder.mkdir(exist_ok=True)
    with open(folder / LOCK, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Failure(
                "an autopilot runs in this workspace already; run `epc watch` to wait on the host"
            ) from None
        yield


def error_of(stderr: str, code: int) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else f"exited {code}"


def covered(line: str, item: str, found: Sequence[steps.Step]) -> bool:
    """Whether a due step runs the command that a step's line on item names."""
    match = RUN.search(line)
    try:
        words = shlex.split(match.group(1))[1:3] if match else None
    except ValueError:
        words = None
    return any(item == step.item and words == step.args[:2] for step in found)


class Autopilot:
    """The loop over a Watch and the plan of steps.due.

    printed   line -> its item or branch, for each line printed and its item still in the plan
    told      the lines of steps' output printed in this run
    offered   line of a task that can start -> whether the first pass printed it
    tried     command -> what held when it last ran, for each command still in the plan
    carry     the lines a step printed, held until the plan after it drops those that plan runs
    failed    the last step and its `failed` line, held until the plan after it says
              whether the step is still due as it was; else None
    mark      the fingerprint of the branches the last plan read
    unpassed  the default branches whose checks the last plan read as pending or failed
              (steps.broken)
    falls     the host's times at which the last plan expects a feature to fall quiet
              (steps.refreshes)
    since     the end of the window whose lines are printed; None before the first
    ended     whether signals are ignored, as the run prints its last lines
    first     whether the first pass runs: its lines end nothing
    noted     whether the run ends once its pass settles
    woken     as noted, for a task that can start, which holds no clean merge back
    polled    whether the poll before the next merge ran
    """

    def __init__(
        self, ws: layout.Workspace, waiter: Waiter, out: TextIO, err: TextIO, epc: list[str]
    ) -> None:
        self.ws, self.waiter, self.out, self.err, self.epc = ws, waiter, out, err, epc
        self.printed, self.tried, self.carry, self.told = {}, {}, [], set()
        self.offered: dict[str, bool] = {}
        self.unpassed, self.falls = [], []
        self.woken = False
        self.failed: tuple[steps.Step, str] | None = None
        self.since: str | None = None
        self.ended = False
        self.wait = 0.0
        self.mark = self.child = self.pending = None
        self.running = False
        self.first, self.noted, self.stale, self.stopping, self.polled = (
            True,
            False,
            False,
            False,
            False,
        )

    @property
    def watch(self) -> Watch:
        assert self.waiter.watch is not None
        return self.waiter.watch

    def say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def notice(self, item: str, line: str) -> None:
        """Prints a line for the orchestrator once; one past the first pass ends the run."""
        if line in self.printed:
            return
        # A signal between the two prints the line twice rather than never.
        self.say(line)
        self.printed[line] = item
        self.noted = self.noted or not self.first

    def offer(self, step: steps.Step) -> None:
        """Prints the line of a task that can start, once; it holds no clean merge back."""
        line = step.line()
        if line not in self.offered:
            self.say(line)
            self.offered[line] = self.first
        self.woken = self.woken or (step.wakes and not self.offered[line])

    def report(self, lines: Sequence[str]) -> None:
        """Prints the watch's lines; they end the run."""
        for line in lines:
            self.say(line)
        self.since = self.watch.window
        self.noted = self.noted or bool(lines)

    def fingerprint(self) -> str:
        """The branch tips of each primary and of its origin,
        as one text; a read that fails counts as its error."""
        found = []
        for repo in sorted(self.ws.repos):
            primary = layout.path(self.ws, repo)
            if not (primary / ".git").is_dir():
                continue
            for command in (
                ["for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"],
                ["worktree", "list", "--porcelain"],
                ["ls-remote", "--heads", "origin"],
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
        self.mark = self.fingerprint()
        self.unpassed, self.falls = [], []
        try:
            found = steps.due(self.ws, self.unpassed, self.falls)
        except Failure as error:
            host = error.error if isinstance(error, worktree.Unread) else None
            ends = host is not None and host.status in (401, 403) and not host.limited
            if ends or not isinstance(error, worktree.Unread):
                self.report([f"epc autopilot: {error}"])
                return None
            self.stale = True
            self.wait = host.wait if host else 0.0
            # The autopilot reads again by itself.
            self.waiter.retrying(str(error).removesuffix("; run `epc next` again"), host)
            return None
        self.stale, self.wait = False, 0.0
        return found

    def prune(self, found: list[steps.Step]) -> None:
        items_of = {step.item for step in found}
        commands = {step.command() for step in found}
        self.printed = {line: item for line, item in self.printed.items() if item in items_of}
        self.tried = {command: held for command, held in self.tried.items() if command in commands}

    def release(self, found: list[steps.Step]) -> None:
        """Prints the lines and the failure held that no due step stands for,
        then each step left."""
        self.carry = [(line, item) for line, item in self.carry if not covered(line, item, found)]
        if self.failed is not None:
            failed, line = self.failed
            due = [
                step.held
                for step in found
                if step.command() == failed.command() and not step.judgement
            ]
            # Work a sync left undone is due again, or another process did it.
            # Another step may be done but for its follow-up, which no plan names.
            if failed.held not in due if due else failed.number == steps.SYNC:
                print(line, file=self.err)
                self.failed = None
        self.hand_over()
        for step in found:
            if step.number == steps.START:
                self.offer(step)
            elif step.judgement:
                self.notice(step.item, step.line())

    def hand_over(self) -> None:
        """Prints the lines and the failure held."""
        for line, item in self.carry:
            if line not in self.told:
                self.notice(item, line)
                self.told.add(line)
        if self.failed is not None:
            failed, line = self.failed
            self.notice(failed.item, line)
        self.carry, self.failed = [], None

    def end(self) -> None:
        """Prints what the run still holds, then the time the next run starts from."""
        self.hand_over()
        if self.since is not None:
            self.say(f"since {self.since}")

    def runnable(self, found: list[steps.Step]) -> steps.Step | None:
        """The first step to run.
        A clean merge waits while a printed line stands, a failed default branch's aside."""
        broken = {step.item for step in found if step.number == steps.BROKEN}
        for step in found:
            if step.judgement or self.tried.get(step.command()) == step.held:
                continue
            if step.number == steps.CLEAN and (self.noted or set(self.printed.values()) - broken):
                continue
            return step
        return None

    def settle(self) -> None:
        """Plans and runs steps until none is due that needs no judgement."""
        while True:
            found = self.plan()
            if found is None:
                self.hand_over()
                return
            self.prune(found)
            self.release(found)
            step = self.runnable(found)
            if step is None:
                return
            if step.number == steps.CLEAN and not self.polled:
                self.polled = True
                lines = self.waiter.attempt(self.watch.poll)
                self.report(lines)
                if lines or self.watch.changed:
                    continue
            self.execute(step)

    def execute(self, step: steps.Step) -> None:
        command = step.command()
        self.tried[command], self.polled = step.held, False
        self.running, self.pending = True, None
        try:
            proc = subprocess.Popen(
                [*self.epc, *step.args],
                cwd=self.ws.root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            self.child = proc
            if self.pending is not None:
                proc.send_signal(self.pending)
            stdout, stderr = proc.communicate()
            self.read(step, stdout, stderr, proc.returncode)
        finally:
            self.child, self.running = None, False
        if self.stopping:
            self.failed = None  # The signal ended the step, which the next run finds due.
            raise Stop

    def read(self, step: steps.Step, stdout: str, stderr: str, code: int) -> None:
        """Holds the step's lines for the orchestrator; the rest of its output goes to stderr."""
        for line in stdout.splitlines():
            opening = OPENING.match(line) if step.number in (steps.SYNC, steps.REFRESH) else None
            if opening and (
                step.number == steps.SYNC
                or opening.group(1) != step.item
                or EPIC_NOTICE.match(line)
            ):
                self.carry.append((line, opening.group(1)))
            else:
                print(line, file=self.err)
        print(stderr, end="", file=self.err)
        if code == 0:
            self.say(f"ran `{step.command()}`: {step.held}")
        else:
            self.failed = step, f"failed `{step.command()}`: {error_of(stderr, code)}"

    def signalled(self, number: int, frame: FrameType | None) -> None:
        if self.ended:
            return
        self.stopping = True
        if not self.running:
            self.ended = True
            raise Stop
        if self.child is None:
            self.pending = number
        elif self.child.poll() is None:
            self.child.send_signal(number)

    def moved(self) -> bool:
        return self.fingerprint() != self.mark

    def rechecked(self) -> bool:
        """Whether an unpassed default branch has a new head or verdict; no watch reports one."""
        for session, repo, branch, was in self.unpassed:
            found = self.waiter.attempt(session.branch_checks, repo, branch)
            if found is None or (found.head, found.verdict) != (was.head, was.verdict):
                return True
        return False

    def fell(self) -> bool:
        """Whether the host's time passed the next of falls."""
        return bool(self.falls) and (self.watch.session.now or "") >= min(self.falls)

    def run(self, prs: Sequence[str], since: str | None) -> None:
        lines = self.waiter.open(prs, None, since, str(self.ws.root))
        self.report(lines)
        self.settle()
        self.first = False
        while not (self.noted or self.woken):
            self.waiter.pause(self.wait)
            lines = self.waiter.attempt(self.watch.poll)
            self.report(lines)
            if (
                lines
                or self.watch.changed
                or self.stale
                or self.fell()
                or self.moved()
                or self.rechecked()
            ):
                self.settle()


def main(
    since: str | None = None,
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
        # Every way out of the run passes end; a signal before ended is set is one more way out.
        try:
            try:
                with alone(root):
                    pilot.run((), since)
            finally:
                pilot.ended = True
        finally:
            pilot.end()
        return 0
    except Stop:
        if pilot.since is None:
            again = ["epc", "autopilot", *(["--since", since] if since else [])]
            pilot.say(f"stopped before the watch began; run `{shlex.join(again)}` again")
        return 0
    except (watch.Failure, items.Failure, provider.HostError) as error:
        style.emit(f"epc autopilot: {error}", style.FAILED, err)
        return 1
    finally:
        for number, handler in held.items():
            signal.signal(number, handler)
