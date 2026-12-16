"""The machine's check turn: one command at a time per user and machine, across every workspace.

A turn is one whole-file exclusive flock on <cache>/lock/check, taken by this process and held
through its open file description, which its command inherits at descriptor 10 or above: the
turn lasts while any process holds that description: the launcher, or a process of its command
that keeps it open. <cache>/lock/holder holds the holder's line:
`<branch> in <workspace>, since <YYYY-MM-DD HH:MM:SS>, pid <pid>`. The command's environment
holds the marker EPICYCLE_TURN, `<pid>:<the absolute real path of lock/check>`.

Once the command exits, the launcher empties holder and releases the lock, so a process the
command leaves running holds no turn. Where the launcher is killed, the turn lasts until the last
process holding the description exits, and the holder's line stays until the next holder writes
its own, which it composes before taking the lock.

A take that finds the lock held runs its command at once where a line of holder names the pid
of a live marker naming this lock, or of an ancestor of the take, or where the take holds the
turn's description itself; any other take prints one waiting line on stderr and waits its turn,
the kernel serving waiters in arrival order. A waiting line whose holder's pid is dead names
lsof on lock/check, else fuser where lsof is missing, which lists the processes holding the
turn; a turn holds as long as they run. A waiting take runs no signal handler, so it keeps its place; a termination, a hangup or
an interrupt ends it.
Holding the lock it passes a termination and a hangup on to the command and ignores an
interrupt, which the terminal sends the command's group. A signal ignored at the start stays
ignored and is passed to no one.

A refusal is one line on stderr and exit status 75, the command unrun. A command that fails to
start exits 127 where it is missing, else 126. The command inherits the caller's descriptors and
the turn's; holder's stays closed to it.

Environment: EPICYCLE_CACHE (the cache folder: layout.cache_folder), EPICYCLE_TURN (the marker).
"""

import errno
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import layout

MARKER = "EPICYCLE_TURN"
FOLDER = "lock"
CHECK = "check"
HOLDER = "holder"
REFUSED = 75
WAITING = "epc: waiting for the check of {holder}"
WAITING_ANY = "epc: waiting for another check"
WAITING_GONE = ("epc: waiting for the check of {holder}, its launcher gone; the processes holding the turn: "
                "{lister} {path}")
UNWRITABLE = "epc: cannot write {path}: {error}; allow writes to {folder}"
UNLOCKABLE = "epc: cannot lock {path}: {error}; set EPICYCLE_CACHE to a local folder"
PARENT_GONE = "epc: the caller exited while its command waited for the check turn; the command did not run"
# The signals a turn passes on to its command.
PASSED = (signal.SIGTERM, signal.SIGHUP)
# The signals that end a waiting take.
ENDING = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
# Seconds between a waiting take's reads of its parent.
WATCH_INTERVAL = 0.1
HOLDER_PID = re.compile(r"\bpid ([0-9]+)$")
# The lowest descriptor the command inherits the turn at, above the ones scripts redirect by number.
INHERITED = 10
# Folders listing this process's descriptors.
FD_FOLDERS = ("/dev/fd", "/proc/self/fd")


class Refusal(Exception):
    """A take that cannot lock; the message is its one line."""


def lock_paths():
    """(the lock folder, lock/check, lock/holder) under the cache folder."""
    folder = layout.cache_folder() / FOLDER
    return folder, folder / CHECK, folder / HOLDER


def open_files(folder, paths, fds):
    """Appends to fds the descriptor of each of paths, created with their folder where missing and
    opened without truncating."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for path in paths:
            fds.append(os.open(path, os.O_RDWR | os.O_CREAT, 0o666))
    except OSError as error:
        raise Refusal(UNWRITABLE.format(path=error.filename or folder, error=error.strerror or error,
                                        folder=folder))


def try_lock(fd, check):
    """Whether the flock on check is taken without waiting; refused where the file system refuses it."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return False
        raise Refusal(UNLOCKABLE.format(path=check, error=error.strerror or error))


def read_holder(fd):
    """The lines of holder; none where it fails to read."""
    try:
        data = os.pread(fd, 1 << 16, 0)
    except OSError:
        return []
    return [line.strip() for line in data.decode("utf-8", "replace").splitlines() if line.strip()]


def holder_pids(lines):
    return {int(match[1]) for match in map(HOLDER_PID.search, lines) if match}


def alive(pid):
    """Whether a process pid runs, one of another user's included."""
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def same_file_fds(fd):
    """The descriptors of this process, fd's apart, open on fd's file."""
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


def turn_fds():
    """The descriptors of this process open on lock/check, to pass on to a command started inside a turn."""
    try:
        fd = os.open(lock_paths()[1], os.O_RDONLY)
    except OSError:
        return ()
    try:
        return tuple(same_file_fds(fd))
    finally:
        os.close(fd)


def holds_turn(fd, holder_fd):
    """Whether this process holds the flock on fd's file through another, inherited descriptor: only
    the description holding it takes it again without waiting. Where the lock frees between the
    caller's try and this one, the probe takes the lock: with no holder line the lock was free, and
    the probe is released."""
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


def read_marker(check):
    """The pid of the environment's marker where it names check; None for any other."""
    pid, colon, path = os.environ.get(MARKER, "").partition(":")
    return int(pid) if colon and pid.isdigit() and path == str(check) else None


def proc_parent(pid):
    """The parent of pid read from /proc; 0 where it fails to read."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
        return int(stat[stat.rindex(")") + 2:].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def ps_parents():
    """{pid: parent pid} of the machine's processes as ps lists them; empty where ps fails."""
    try:
        run = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True, text=True)
    except OSError:
        return {}
    pairs = (line.split() for line in run.stdout.splitlines()) if run.returncode == 0 else ()
    return {int(pair[0]): int(pair[1]) for pair in pairs if len(pair) == 2 and all(f.isdigit() for f in pair)}


def ancestors():
    """The pids of this process's ancestors, as far as their parents read: from /proc where it
    exists, else from ps."""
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


def checked_out_branch(checkout):
    """The branch checked out at checkout, as git reads it; None where its HEAD is detached or git fails."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
    try:
        run = subprocess.run(["git", "symbolic-ref", "-q", "--short", "HEAD"], cwd=checkout, capture_output=True,
                             text=True, env=env)
    except OSError:
        return None
    return (run.stdout.strip() or None) if run.returncode == 0 else None


def place_of(directory):
    """`<branch> in <workspace>` of directory: the checkout's branch, a detached HEAD's checkout by
    its path within the workspace; the workspace its folder, else the checkout's root, else
    directory itself."""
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


def current_place():
    """place_of the current directory; `no current directory` where it fails to read."""
    try:
        directory = os.getcwd()
    except OSError:
        return "no current directory"
    return place_of(directory)


def dispositions():
    """{signal: its disposition} of each signal a take handles."""
    return {signum: signal.getsignal(signum) for signum in ENDING}


def set_handlers(saved, handler, signums=ENDING):
    """Sets handler for each of signums that saved holds unignored."""
    for signum in signums:
        if saved[signum] is not signal.SIG_IGN:
            signal.signal(signum, handler)


def restore(saved):
    for signum, previous in saved.items():
        signal.signal(signum, previous if previous is not None else signal.SIG_DFL)


class Watch:
    """A thread that ends the process with REFUSED once its parent is gone, until stopped."""

    def __init__(self, parent):
        self.parent = parent
        self.held = threading.Event()
        self.mutex = threading.Lock()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while not self.held.wait(WATCH_INTERVAL):
            if os.getppid() != self.parent:
                with self.mutex:
                    if not self.held.is_set():
                        os.write(2, f"{PARENT_GONE}\n".encode())
                        os._exit(REFUSED)
                return

    def stop(self):
        with self.mutex:
            self.held.set()


class Turn:
    """The signal handlers of a turn: a termination and a hangup pass on to the command, held
    back until it starts; an interrupt is ignored."""

    def __init__(self, saved):
        self.child, self.pending = None, []
        set_handlers(saved, self.pass_on, PASSED)
        set_handlers(saved, lambda signum, frame: None, (signal.SIGINT,))

    def pass_on(self, signum, frame):
        if self.child is None:
            self.pending.append(signum)
        else:
            self.child.send_signal(signum)

    def run(self, command, env):
        """Runs command as a child with env; its exit status, 128 + n for a command ended by signal n."""
        try:
            child = subprocess.Popen(command, env=env, close_fds=False)
        except OSError as error:
            print(f"epc: cannot run {command[0]}: {error.strerror or error}", file=sys.stderr)
            # A name searched on PATH whose last entry is a file fails with ENOTDIR; execvp skips it.
            missing = error.errno == errno.ENOENT or error.errno == errno.ENOTDIR and "/" not in command[0]
            return 127 if missing else 126
        self.child = child
        for signum in self.pending:
            child.send_signal(signum)
        status = child.wait()
        return 128 - status if status < 0 else status


def wait(fd, check, watch, saved):
    """Waits for the flock on check with each ending signal at its default: a handler run during
    the wait restarts the lock call at the queue's end."""
    set_handlers(saved, signal.SIG_DFL)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as error:
        raise Refusal(UNLOCKABLE.format(path=check, error=error.strerror or error))
    finally:
        if watch:
            watch.stop()


def take(command, watch=False):
    """Runs command, an argument list, in the machine's check turn; its exit status, REFUSED for a
    refusal. watch: leave the queue with REFUSED once the parent is gone."""
    parent = os.getppid()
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
            inside = (marker if marker in pids and alive(marker)
                      else next((pid for pid in ancestors() if pid in pids), None))
            if inside is None and holds_turn(check_fd, holder_fd):
                inside = os.getpid()
            if inside is not None:
                return Turn(saved).run(command, dict(os.environ, **{MARKER: f"{inside}:{check}"}))
            if not try_lock(check_fd, check):
                gone = pids and not any(map(alive, pids))
                lister = "lsof" if shutil.which("lsof") else "fuser"
                print(WAITING_GONE.format(holder=lines[0], lister=lister, path=check) if gone
                      else WAITING.format(holder=lines[0]) if lines else WAITING_ANY, file=sys.stderr, flush=True)
                wait(check_fd, check, Watch(parent) if watch else None, saved)
        line = f"{place}, since {time.strftime('%Y-%m-%d %H:%M:%S')}, pid {os.getpid()}\n"
        turn = Turn(saved)
        try:
            os.ftruncate(holder_fd, 0)
            os.pwrite(holder_fd, line.encode(), 0)
        except OSError as error:
            raise Refusal(UNWRITABLE.format(path=holder, error=error.strerror or error, folder=folder))
        fds.append(fcntl.fcntl(check_fd, fcntl.F_DUPFD, INHERITED))
        status = turn.run(command, dict(os.environ, **{MARKER: f"{os.getpid()}:{check}"}))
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
        print(refusal, file=sys.stderr)
        return REFUSED
    finally:
        for fd in fds:
            os.close(fd)
        restore(saved)
