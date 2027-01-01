"""The locks of one user and machine: the check turn, and those of the writers of one item."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import HELP
from . import LOCK_REFUSED as REFUSED
from . import environment
from . import launcher
from . import layout

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator
    from types import FrameType
    from typing import TextIO

    Handler = Callable[[int, FrameType | None], object] | int | None

SYNOPSIS = "epc lock [-h] -- <command> [<arguments>]"
DESCRIPTION = """Run <command> with its arguments, with no shell, in the machine's check turn:
one turn at a time per user and machine, across workspaces.
The command gets your current directory, environment and streams.
While another command has the turn, epc prints whose it is and waits without limit.
A command started inside a turn runs at once.
epc exits with the command's status: 128 + n where signal n ended it,
127 where it is not found and 126 where it cannot run.
Where epc refuses, it prints one line, exits 75 and does not run the command."""
UNKNOWN = (
    "epc lock: unknown option {option}; the only option is -h; "
    f"if a newer epc has this one, {launcher.UPGRADE}"
)
TAKES = f"epc lock: give a command after --: {SYNOPSIS}"
MARKER = environment.TURN.name
FOLDER = "lock"
CHECK = "check"
HOLDER = "holder"
# What started gives for a running process whose start cannot be read.
UNREAD = "?"
# The kinds alone locks, in the order one process takes them, so no two wait for each other.
KINDS = ("workspace", "repo", "item")
WAITING = "epc: waiting for the check of {holder}"
WAITING_ANY = "epc: waiting for another check"
WAITING_GONE = (
    "epc: waiting for the check of {holder}; its epc has exited, but processes it started "
    "still have the turn; list them with `{lister} {path}`"
)
WAITING_NAME = "epc: waiting for another command to finish with {name}"
UNWRITABLE = "cannot write {path}: {error}; allow writes to {folder}"
UNLOCKABLE = "cannot lock {path}: {error}; set EPICYCLE_CACHE to a local folder"
PASSED = (signal.SIGTERM, signal.SIGHUP)
ENDING = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
HOLDER_PID = re.compile(r"\bpid ([0-9]+)$")
# The lowest descriptor number at which the command inherits the turn,
# above those scripts redirect by number.
INHERITED = 10
FD_FOLDERS = ("/dev/fd", "/proc/self/fd")


# kind -> the names this process holds, lowered.
HELD: dict[str, set[str]] = {kind: set() for kind in KINDS}


class Refusal(Exception):
    """A request that cannot lock."""


def say(line: str) -> None:
    """Writes line to stderr, unbuffered: a failed write changes neither the exit status
    nor what runs."""
    if sys.stderr is None:  # closed at the start, so descriptor 2 may be a lock's file
        return
    with contextlib.suppress(OSError):
        os.write(2, f"{line}\n".encode(errors="backslashreplace"))


def lock_paths() -> tuple[Path, Path, Path]:
    """(lock folder, lock/check, lock/holder) under the cache folder."""
    folder = layout.cache_folder() / FOLDER
    return folder, folder / CHECK, folder / HOLDER


def open_files(folder: Path, paths: tuple[Path, ...], fds: list[int]) -> None:
    """Appends each path's descriptor to fds, so the caller closes them."""
    try:
        lock_paths()[0].mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        for path in paths:
            fds.append(os.open(path, os.O_RDWR | os.O_CREAT, 0o666))
    except OSError as error:
        raise Refusal(
            UNWRITABLE.format(
                path=error.filename or folder, error=error.strerror or error, folder=folder
            )
        )


def try_lock(fd: int, check: str | Path) -> bool | None:
    """Whether the flock is taken without waiting; raises Refusal where the file system refuses."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return False
        raise Refusal(UNLOCKABLE.format(path=check, error=error.strerror or error))


def try_flock(handle: TextIO, kind: int) -> bool:
    """Whether the lock of kind on a file of a workspace is taken without waiting."""
    try:
        fcntl.flock(handle, kind | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as error:
        from .git import Failure

        raise Failure(
            f"cannot lock {handle.name}: {error.strerror}; "
            "keep the workspace on a local file system"
        ) from None
    return True


def wait_lock(fd: int, path: str | Path) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as error:
        raise Refusal(UNLOCKABLE.format(path=path, error=error.strerror or error))


def holds_any() -> bool:
    """Whether this process holds a lock of alone."""
    return any(HELD.values())


@contextlib.contextmanager
def alone(kind: str, *names: str) -> Generator[None]:
    """Keeps the machine's other commands off names of kind until the block ends:
    a workspace's path, a repo's owner/repo, an item's owner/repo#<n>, in any case.
    Waits without limit, naming what it waits for on stderr.
    Names the process holds already pass at once, and stay held after the block.
    A command names all it needs of a kind in one call, and takes the kinds in KINDS' order;
    an AssertionError refuses another order."""
    wanted = {name.lower(): name for name in names if name.lower() not in HELD[kind]}
    assert not wanted or not any(HELD[later] for later in KINDS[KINDS.index(kind) :]), (
        f"{kind} {', '.join(wanted.values())} asked for while holding {HELD}"
    )
    folder, fds = lock_paths()[0] / kind, []
    paths = {name: folder / hashlib.sha256(name.encode()).hexdigest() for name in sorted(wanted)}
    try:
        open_files(folder, tuple(paths.values()), fds)
        for fd, (name, path) in zip(fds, paths.items()):
            if not try_lock(fd, path):
                print(WAITING_NAME.format(name=wanted[name]), file=sys.stderr, flush=True)
                wait_lock(fd, path)
        HELD[kind] |= paths.keys()
        yield
    finally:
        HELD[kind] -= paths.keys()
        for fd in fds:
            os.close(fd)


def read_holder(fd: int) -> list[str]:
    try:
        data = os.pread(fd, 1 << 16, 0)
    except OSError:
        return []
    return [line.strip() for line in data.decode("utf-8", "replace").splitlines() if line.strip()]


def holder_pids(lines: list[str]) -> set[int]:
    return {int(match[1]) for match in map(HOLDER_PID.search, lines) if match}


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def proc_stat(pid: int) -> list[str]:
    """The fields of /proc/<pid>/stat after the process's name, the state first;
    [] where it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
        return stat[stat.rindex(")") + 2 :].split()
    except (OSError, ValueError):
        return []


def started(pid: int) -> str:
    """When the running process pid started, to tell it from a later process with its number:
    one word, the same in every environment.
    "" where no process pid runs; UNREAD where it runs and its start cannot be read."""
    if not 0 < pid < 2**31:
        return ""
    if os.path.isdir("/proc/self"):
        fields = proc_stat(pid)
        # Field 22 of the file, the first of these being field 3.
        if len(fields) > 19:
            return fields[19]
    else:
        env = {**environment.copy(), "LC_ALL": "C", "TZ": "UTC"}
        command = ["ps", "-o", "lstart=", "-p", str(pid)]
        try:
            run = subprocess.run(command, capture_output=True, text=True, env=env)
        except OSError:
            pass
        else:
            if run.stdout.strip():
                return "-".join(run.stdout.split())
    return UNREAD if alive(pid) else ""


def same_file_fds(fd: int) -> list[int]:
    target = os.fstat(fd)
    for folder in FD_FOLDERS:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        found = []
        for other in sorted(int(name) for name in names if name.isdigit() and int(name) != fd):
            try:
                seen = os.fstat(other)
            except OSError:
                continue
            if (seen.st_dev, seen.st_ino) == (target.st_dev, target.st_ino):
                found.append(other)
        return found
    return []


def turn_fds() -> tuple[int, ...]:
    try:
        fd = os.open(lock_paths()[1], os.O_RDONLY)
    except OSError:
        return ()
    try:
        return tuple(same_file_fds(fd))
    finally:
        os.close(fd)


def holds_turn(fd: int, holder_fd: int) -> bool:
    """Whether another descriptor of this process holds the flock.
    A probe that takes the lock finds it free where holder has no line, and is released."""
    for other in same_file_fds(fd):
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            continue
        if read_holder(holder_fd):
            return True
        try:
            fcntl.flock(other, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    return False


def read_marker(check: str | Path) -> int | None:
    pid, colon, path = environment.TURN.read().partition(":")
    return int(pid) if colon and pid.isdigit() and path == str(check) else None


def proc_parent(pid: int) -> int:
    try:
        return int(proc_stat(pid)[1])
    except (ValueError, IndexError):
        return 0


def ps_parents() -> dict[int, int]:
    try:
        run = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True, text=True
        )
    except OSError:
        return {}
    pairs = (line.split() for line in run.stdout.splitlines()) if run.returncode == 0 else ()
    return {
        int(pair[0]): int(pair[1])
        for pair in pairs
        if len(pair) == 2 and all(f.isdigit() for f in pair)
    }


def ancestors() -> list[int]:
    if os.path.isdir("/proc/self"):
        parent_of = proc_parent
    else:
        parent_of = ps_parents().get
    found = []
    pid = os.getppid()
    while pid and pid > 1 and pid not in found:
        found.append(pid)
        pid = parent_of(pid)
    return found


def checked_out_branch(checkout: str | Path) -> str | None:
    env = environment.copy(without=("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"))
    try:
        run = subprocess.run(
            ["git", "symbolic-ref", "-q", "--short", "HEAD"],
            cwd=checkout,
            capture_output=True,
            text=True,
            env=env,
        )
    except OSError:
        return None
    return (run.stdout.strip() or None) if run.returncode == 0 else None


def place_of(directory: str | Path) -> str:
    """`<branch> in <workspace>` for directory; a detached HEAD gives its checkout's path."""
    directory = Path(directory).resolve()
    try:
        workspace = layout.find_workspace(directory)
    except (layout.LayoutError, OSError):
        workspace = None
    checkout = layout.checkout_root(directory, top=workspace)
    if checkout is None:
        return f"no checkout in {workspace or directory}"
    branch = checked_out_branch(checkout)
    if branch is None:
        branch = os.path.relpath(checkout, workspace) if workspace else "detached HEAD"
    return f"{branch} in {workspace or checkout}"


def current_place() -> str:
    try:
        directory = os.getcwd()
    except OSError:
        return "no current directory"
    return place_of(directory)


def dispositions() -> dict[signal.Signals, Handler]:
    return {signum: signal.getsignal(signum) for signum in ENDING}


def set_handlers(
    saved: dict[signal.Signals, Handler],
    handler: Handler,
    signums: tuple[signal.Signals, ...] = ENDING,
) -> None:
    """Skips a signal that was ignored at the start."""
    for signum in signums:
        if saved[signum] is not signal.SIG_IGN:
            signal.signal(signum, handler)


def restore(saved: dict[signal.Signals, Handler]) -> None:
    for signum, previous in saved.items():
        signal.signal(signum, previous if previous is not None else signal.SIG_DFL)


class Turn:
    """Passes a termination and a hangup on to the command, holding them until it starts;
    ignores an interrupt."""

    def __init__(self, saved: dict[signal.Signals, Handler]) -> None:
        self.child, self.pending = None, []
        set_handlers(saved, self.pass_on, PASSED)
        set_handlers(saved, lambda signum, frame: None, (signal.SIGINT,))

    def pass_on(self, signum: int, frame: FrameType | None) -> None:
        if self.child is None:
            self.pending.append(signum)
        else:
            self.child.send_signal(signum)

    def run(self, command: list[str], env: dict[str, str]) -> int:
        """The exit status: 128 + n for a command ended by signal n, 127 where missing, else 126."""
        try:
            child = subprocess.Popen(command, env=env, close_fds=False)
        except OSError as error:
            say(f"epc: cannot run {command[0]}: {error.strerror or error}")
            # A name searched on PATH whose last entry is a file fails with ENOTDIR;
            # execvp skips it.
            missing = (
                error.errno == errno.ENOENT
                or error.errno == errno.ENOTDIR
                and "/" not in command[0]
            )
            return 127 if missing else 126
        self.child = child
        for signum in self.pending:
            child.send_signal(signum)
        status = child.wait()
        return 128 - status if status < 0 else status


def wait(fd: int, check: str | Path, saved: dict[signal.Signals, Handler]) -> None:
    """Waits with each ending signal at its default,
    since a handler run during the wait restarts the lock call at the queue's end."""
    set_handlers(saved, signal.SIG_DFL)
    wait_lock(fd, check)


def take(command: list[str]) -> int:
    """Runs command in the machine's check turn; the exit status is REFUSED for a refusal."""
    saved = dispositions()
    folder, check, holder = lock_paths()
    fds = []
    try:
        open_files(folder, (check, holder), fds)
        check_fd, holder_fd = fds
        check = Path(os.path.realpath(check))
        place = current_place()
        if not try_lock(check_fd, check):
            lines = read_holder(holder_fd)
            pids = holder_pids(lines)
            marker = read_marker(check)
            inside = (
                marker
                if marker in pids and alive(marker)
                else next((pid for pid in ancestors() if pid in pids), None)
            )
            if inside is None and holds_turn(check_fd, holder_fd):
                inside = os.getpid()
            if inside is not None:
                return Turn(saved).run(command, {**environment.copy(), MARKER: f"{inside}:{check}"})
            if not try_lock(check_fd, check):
                gone = pids and not any(map(alive, pids))
                lister = "lsof" if shutil.which("lsof") else "fuser"
                say(
                    WAITING_GONE.format(
                        holder=lines[0], lister=lister, path=shlex.quote(str(check))
                    )
                    if gone
                    else WAITING.format(holder=lines[0])
                    if lines
                    else WAITING_ANY
                )
                wait(check_fd, check, saved)
        line = f"{place}, since {time.strftime('%Y-%m-%d %H:%M:%S')}, pid {os.getpid()}\n"
        turn = Turn(saved)
        try:
            os.ftruncate(holder_fd, 0)
            os.pwrite(holder_fd, line.encode(), 0)
        except OSError as error:
            raise Refusal(
                UNWRITABLE.format(path=holder, error=error.strerror or error, folder=folder)
            )
        fds.append(fcntl.fcntl(check_fd, fcntl.F_DUPFD, INHERITED))
        status = turn.run(command, {**environment.copy(), MARKER: f"{os.getpid()}:{check}"})
        try:
            os.ftruncate(holder_fd, 0)
        except OSError:
            pass
        try:
            fcntl.flock(check_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return status
    except Refusal as refusal:
        say(f"epc: {refusal}")
        return REFUSED
    finally:
        for fd in fds:
            os.close(fd)
        restore(saved)


def main(arguments: list[str]) -> int:
    """epc lock: runs the command that arguments hold after their --."""
    split = arguments.index("--") if "--" in arguments else len(arguments)
    options, command = arguments[:split], arguments[split + 1 :]
    first = options[0] if options else None
    if [first] in HELP:
        from . import cli

        return cli.main(["lock", "-h"])
    if first is None and command and command[0]:
        return take(command)
    unknown = first is not None and first.startswith("-") and first != "-"
    say(UNKNOWN.format(option=first) if unknown else TAKES)
    return REFUSED
