"""Running a command or a check in the machine's check turn, through `epc lock`."""

from __future__ import annotations

import contextlib
import importlib
import io
import os
import pkgutil
import queue
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Iterable
from pathlib import Path
from types import FrameType
from typing import IO
from typing import BinaryIO

from . import config
from . import hooks
from . import launcher
from . import layout
from . import lock
from .check import check_env
from .git import Failure

# Exits with the command's status: 75 becomes 1; a command ended by signal n gives 128 + n.
# A termination or hangup ends the command's whole tree.
# A second one kills each process instead:
# two clock seconds or more after the first, or GRACE seconds.
MAP = r"""
import errno, os, signal, subprocess, sys, time
GRACE, AGAIN, ROUND, PROC = 10, 2, 0.1, "/proc"
child, pending, killing, first = None, [], [], []

def table():
    # ({ppid: [pid]}, {pid: start key}) of the live processes, from PROC's stat files else ps.
    children, live = {}, {}
    if os.path.isdir(PROC):
        for name in os.listdir(PROC):
            try:
                with open(os.path.join(PROC, name, "stat")) as stat:
                    data = stat.read()
                rest = data[data.rindex(")") + 2:].split()
                state, ppid, start = rest[0], int(rest[1]), rest[19]
            except (OSError, ValueError, IndexError):
                continue
            if name.isdigit() and state != "Z":
                children.setdefault(ppid, []).append(int(name))
                live[int(name)] = start
        if os.getpid() in live:
            return children, live
        children, live = {}, {}
    try:
        ps = subprocess.Popen(["ps", "-A", "-o", "pid=,ppid=,stat=,lstart="], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, universal_newlines=True)
    except OSError:
        return children, live
    for fields in (line.split() for line in ps.communicate()[0].splitlines()):
        if (len(fields) >= 4 and fields[0].isdigit() and fields[1].isdigit() and not fields[2].startswith("Z")
                and int(fields[0]) != ps.pid):
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
            live[int(fields[0])] = " ".join(fields[3:])
    return children, live

def tree(roots):
    children, live = table()
    found = {pid: start for pid, start in roots.items() if live.get(pid) == start}
    todo = [os.getpid(), *found]
    while todo:
        for pid in children.get(todo.pop(), ()):
            if pid not in found:
                found[pid] = live[pid]
                todo.append(pid)
    return found

def send(processes, signum):
    reached = set()
    for process in processes:
        try:
            os.kill(process[0], signum)
            reached.add(process)
        except OSError:
            pass
    return reached

def end(signum):
    reached, signalled = {}, set()
    deadline = time.monotonic() + GRACE
    while True:
        if time.monotonic() >= deadline:
            killing.append(signal.SIGKILL)
        stopped, skipped = set(), set()
        while True:
            new = set(tree(reached).items()) - stopped - skipped
            if not new:
                break
            stopped |= send(new, signal.SIGSTOP)
            skipped |= new - stopped
        if not stopped:
            return
        reached.update(stopped)
        signalled |= send(stopped - signalled, signum)
        if killing:
            send(stopped, signal.SIGKILL)
        send(stopped, signal.SIGCONT)
        time.sleep(ROUND)

def pass_on(signum, frame):
    now = time.monotonic()
    if child is None:
        pending.append(signum)
    elif first:
        if now - first[0] >= AGAIN:
            killing.append(signum)
    else:
        first.append(now)
        end(signum)
        child.send_signal(signum)

for signum, handler in ((signal.SIGTERM, pass_on), (signal.SIGHUP, pass_on),
                        (signal.SIGINT, lambda signum, frame: None)):
    if signal.getsignal(signum) is not signal.SIG_IGN:
        signal.signal(signum, handler)
try:
    child = subprocess.Popen(sys.argv[1:], close_fds=False)
except OSError as error:
    print(f"{sys.argv[1]}: {error.strerror or error}", file=sys.stderr)
    sys.exit(127 if error.errno in (errno.ENOENT, errno.ENOTDIR) else 126)
if pending:
    pass_on(pending[0], None)
status = child.wait()
sys.exit(128 - status if status < 0 else 1 if status == 75 else status)
"""
PYTHON = sys.executable or "python3"
MAPPING = f"exec {shlex.quote(PYTHON)} -I -c {shlex.quote(MAP)}"
CHECK_SHELL = f'{MAPPING} /bin/sh -c "$1"'
# Seconds the last complete line of epc lock's stderr waits before it shows.
# A refusal's line, from an epc lock that exits at once, then shows only in the failure.
HOLD = 0.2
DRAIN = 1.0
# Maps each signal that ends epc while it runs epc lock
# to the signal passed on to that process first.
# An epc lock that holds the turn ignores an interrupt.
ENDING: dict[int, signal.Signals] = {
    signal.SIGTERM: signal.SIGTERM,
    signal.SIGHUP: signal.SIGHUP,
    signal.SIGINT: signal.SIGTERM,
}


class CheckFailed(Failure):
    """A check that ran and failed."""


class TurnRefused(Failure):
    """A check that took no check turn: epc lock refused it, or PATH holds no epc."""


class Relay:
    """Copies the bytes of pipe, a file, to sink, a raw file or None to drop them.
    run reads pipe as it comes and write_out writes to sink, each in a thread of its own,
    so the writer of pipe never waits for sink's reader.
    The last complete line is held back until more comes or hold seconds pass.
    end makes write_out return, once it has written what run read until then.

    held   the line held back, b"" for none
    last   the last line read
    shown  whether last goes to sink
    """

    def __init__(self, pipe: IO[bytes], sink: BinaryIO | io.RawIOBase | None, hold: float) -> None:
        self.pipe, self.sink, self.hold = pipe, sink, hold
        self.held, self.last, self.shown = b"", b"", False
        self.unwritten: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self.ended = False

    def put(self, data: bytes) -> None:
        if not self.ended:
            self.unwritten.put(data)

    def end(self) -> None:
        self.ended = True
        self.unwritten.put(None)

    def write_out(self) -> None:
        for data in iter(self.unwritten.get, None):
            with contextlib.suppress(OSError):
                while data and self.sink is not None:
                    data = data[self.sink.write(data) :]

    def run(self) -> None:
        while True:
            fd = self.pipe.fileno()
            if not select.select([fd], [], [], self.hold if self.held else None)[0]:
                self.put(self.held)
                self.held, self.shown = b"", True
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return
            data = self.held + chunk
            lines = [line for line in data.splitlines() if line.strip()]
            if lines:
                self.last = lines[-1]
            self.held = b""
            if data.endswith(b"\n"):
                cut = data.rfind(b"\n", 0, len(data) - 1) + 1
                data, self.held = data[:cut], data[cut:]
            self.shown = not self.held.strip()
            self.put(data)


class Passing:
    """Handlers for the signals of ENDING, except those ignored at the start.
    Each passes its signal on to the process, as ENDING maps it, once the process starts.

    process  epc lock, None until it starts
    taken    signals received, in order
    saved    {signal: disposition before}
    """

    def __init__(self) -> None:
        self.process, self.taken = None, []
        self.saved = {signum: signal.getsignal(signum) for signum in ENDING}
        for signum, previous in self.saved.items():
            if previous is not signal.SIG_IGN:
                signal.signal(signum, self.pass_on)

    def pass_on(self, signum: int, frame: FrameType | None) -> None:
        self.taken.append(signum)
        if self.process is not None:
            self.process.send_signal(ENDING[signum])

    def started(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        for signum in self.taken:
            process.send_signal(ENDING[signum])

    def restore(self) -> None:
        for signum, previous in self.saved.items():
            signal.signal(signum, previous if previous is not None else signal.SIG_DFL)


def load_kit() -> None:
    """Imports each module of the kit, before a command that writes runs
    and before a read-only command waits.
    An upgrade, or in the kit's own workspace `epc sync`, can replace the code meanwhile.
    The steps of a check turn load the kit once the turn starts."""
    package = __name__.rpartition(".")[0]
    for module in pkgutil.iter_modules([str(Path(__file__).parent)]):
        importlib.import_module(f"{package}.{module.name}")


def run_passing(
    argv: list[str],
    checkout: str | Path,
    env: dict[str, str],
    turn: bool = True,
    fds: Iterable[int] = (),
) -> tuple[int, str, bool]:
    """Runs argv in checkout, handing it fds and the descriptors of a turn this process is in.
    Its stdin is empty.
    With turn, argv runs in the check turn, through epc lock, epc found on env's PATH.
    Its stderr shows as it comes, a refusal's line held back for the failure.
    Once the process exits, its stderr is read DRAIN seconds more at most,
    so a process the command leaves running holds nothing.
    Then returns once all that was read is written or its reader has gone;
    after a signal of ENDING, waits DRAIN seconds more for that at most.
    A signal of ENDING passes on to the process as ENDING maps it:
    a waiting request leaves the queue, a holding one passes the signal to its command.
    Once the process exits, epc exits 128 + the signal's number.
    Returns (exit status, the last line of stderr, whether that line showed).
    Refuses, with turn, where PATH holds no epc.
    An AssertionError refuses a process holding a lock of lock.alone, which argv could wait for."""
    assert not lock.holds_any(), f"{argv} would run under the locks {lock.HELD}"
    load_kit()
    if turn:
        epc = shutil.which("epc", path=env.get("PATH", os.defpath))
        if epc is None:
            raise TurnRefused(f"epc is missing from PATH; run `{hooks.INSTALL}`")
        argv = [epc, "lock", "--", *argv]
    sys.stdout.flush()
    sink = None
    if sys.stderr is not None:  # None where it was closed at the start
        sys.stderr.flush()
        # A buffer's lock held by a daemon thread aborts the interpreter at its exit.
        sink = getattr(sys.stderr.buffer, "raw", sys.stderr.buffer)
    passing = Passing()
    try:
        process = subprocess.Popen(
            argv,
            cwd=checkout,
            env=env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            pass_fds=(*lock.turn_fds(), *fds),
        )
        passing.started(process)
        assert process.stderr is not None
        relay = Relay(process.stderr, sink, HOLD if turn else 0)
        reader = threading.Thread(target=relay.run, daemon=True)
        writer = threading.Thread(target=relay.write_out, daemon=True)
        reader.start()
        writer.start()
        status = process.wait()
        reader.join(DRAIN)
        if not reader.is_alive():
            process.stderr.close()
    finally:
        passing.restore()
    held = relay.held
    if not (turn and status == lock.REFUSED) and held and not reader.is_alive():
        relay.put(held)
    relay.end()
    writer.join(DRAIN if passing.taken else None)
    if passing.taken:
        raise SystemExit(128 + passing.taken[0])
    return status, relay.last.decode(errors="replace").strip(), relay.shown


def refused(what: str, line: str, seen: bool) -> TurnRefused:
    """The line of epc lock; where that line showed already, only what was refused;
    else the exit status."""
    if line and seen:
        return TurnRefused(f"epc lock refused {what}")
    return TurnRefused(f"epc lock refused {what}: {line or f'exit {lock.REFUSED}'}")


def check_in_turn(command: str, checkout: str | Path, kind: str) -> None:
    """Runs command, the check of kind "task" or "feature".
    A failing check raises CheckFailed.
    A refusal by the lock, or a PATH holding no epc, raises TurnRefused."""
    argv = ["sh", "-c", CHECK_SHELL, "sh", command]
    status, line, seen = run_passing(argv, checkout, check_env(kind, checkout))
    if status == lock.REFUSED:
        raise refused(f"the check `{command}`", line, seen)
    if status != 0:
        raise CheckFailed(f"the check `{command}` failed (exit {status})")


def commands_at(ws: layout.Workspace, repo: str, checkout: Path) -> config.Config:
    try:
        return config.checkout_commands(ws, repo, checkout)
    except config.ConfigError as error:
        raise Failure(f"cannot read the {layout.CONFIG} of {checkout}: {error}") from None


def run_check(ws: layout.Workspace, repo: str, checkout: Path, kind: str = "task") -> None:
    """Runs check.<kind>, "task" or "feature", in the machine's check turn.
    Warns where the checkout holds no check, or, for "feature", holds others and no check.feature.
    A failing check raises CheckFailed."""
    commands = commands_at(ws, repo, checkout)
    command = commands.check_feature if kind == "feature" else commands.check_task
    if command is None:
        if not commands.holds_check:
            config.warn_no_check("epc", repo, checkout)
        elif kind == "feature":
            print(f"epc: {config.lacks_check(repo, kind)}")
        return
    print(f"epc: running the check `{command}` in {checkout}")
    check_in_turn(command, checkout, kind)


def check_checkout(feature: bool) -> int:
    """epc check: runs check.task, or check.feature, of the current directory's checkout
    in the machine's check turn, else says which is lacking."""
    place = launcher.hook_place(Path.cwd())
    root = place.root if place else layout.checkout_root(Path.cwd())
    if root is None:
        raise Failure("not inside a git checkout")
    if place is None and layout.stray_workspace(root):
        raise Failure(launcher.REPAIR)
    repo = place.repo if place else None
    if place and repo is None:
        raise Failure(
            f"the workspace does not list the repo of {root}; move it elsewhere, "
            "then run `epc repo add <url>`"
        )
    if repo is None and not (root / config.CONFIG).is_file():
        raise Failure(
            f"{root} has no {config.CONFIG}, and no workspace lists this checkout; "
            "run `epc convert`"
        )
    ws = config.load_workspace(place.workspace.root) if place else None
    try:
        commands = config.checkout_commands(ws, repo, root) if ws and repo else config.load(root)
    except config.ConfigError as error:
        raise Failure(f"cannot read the {config.CONFIG} of {root}: {error}") from None
    command = commands.check_feature if feature else commands.check_task
    if command is None:
        name = repo or root.name
        if commands.holds_check:
            print(f"epc check: {config.lacks_check(name, 'feature' if feature else 'task')}")
        else:
            config.warn_no_check("epc check", name, root)
        return 0
    check_in_turn(command, root, "feature" if feature else "task")
    return 0
