"""The installed `epc` command: runs its own kit, or the kit's checkout where a workspace says so.

Usage: epc <command> [<arguments>]
       epc lock [-h] -- <command> [<arguments>]
       epc --version

Environment: `epc -h` lists each variable.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import layout

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator
    from typing import NoReturn

# The kit this module is in: the installed one for the installed epc.
KIT = Path(__file__).resolve().parents[2]
# A release's file of [{"version", "notes"}] for each release up to its own, newest first.
RELEASES = "releases.json"
COMMAND = Path("bin") / "epc"
# The folders that replace writes in, beside a folder; one older than an hour lost its process.
PLACING = ".placing-"
PLACING_SECONDS = 3600
HOOK = "hook"
LOCK = "lock"
LOCK_SYNOPSIS = "epc lock [-h] -- <command> [<arguments>]"
LOCK_DESCRIPTION = """Run <command> with its arguments, with no shell, in the current directory,
with the caller's environment and streams, in the machine's check turn:
one turn at a time per user and machine, across workspaces.
While another turn holds the lock, epc prints `epc: waiting for the check of <holder>`
and waits without limit.
A command inside a turn runs at once: a descendant of the holder, or one carrying its EPICYCLE_TURN.
It exits with the command's status:
128 + n for a command ended by signal n, 127 for a command not found, 126 for one not runnable.
A refusal is one line on stderr and exit status 75, the command unrun.
The lock is lock/check and lock/holder in EPICYCLE_CACHE,
else in $XDG_CACHE_HOME/epicycle, else in ~/.cache/epicycle.
Where the checkout names a check.feature,
epc task finish and epc feature merge hold a turn from their build to their push;
epc feature check and epc check run their check in one.
The installed epc serves this command."""
LOCK_USAGE = f"""usage: {LOCK_SYNOPSIS}

{LOCK_DESCRIPTION}

  -h  print this usage and run no command"""
LOCK_UNKNOWN = (
    "epc lock: unknown option {option}, -h its one option; a later epc may add the option: "
    "run `pipx upgrade epicycle`"
)
LOCK_TAKES = f"epc lock: takes -- and a command: {LOCK_SYNOPSIS}"
GUARD = "guard"
# vMAJOR.MINOR.PATCH, or with rc<run number> the trial wheel of a release run, on no index.
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:rc([1-9][0-9]*))?")

OUTSIDE = "runs inside a workspace; run `epc setup`"
HOOK_OUTSIDE = (
    f"{OUTSIDE}, or remove the kit's hooks from this clone: "
    "run `git config --remove-section hook.epc-pre-commit`, "
    "then `git config --remove-section hook.epc-pre-push`"
)
UPGRADE = "run `pipx upgrade epicycle` or `uv tool upgrade epicycle`"
REPAIR = "git records this worktree at another folder; run `git worktree repair` here"


class Failure(Exception):
    """A refusal; the command exits 1."""


def short(commit: str) -> str:
    return commit[:12]


def release_key(version: object) -> tuple[int, ...] | None:
    """The key that orders releases, a trial ahead of its release; None for no release."""
    match = RELEASE.fullmatch(version) if isinstance(version, str) else None
    if not match:
        return None
    *numbers, trial = match.groups()
    return (*map(int, numbers), *((0, int(trial)) if trial else (1,)))


def own_release(kit: Path | None = None) -> str | None:
    """The release that kit, by default this one, is; None for a checkout."""
    try:
        return json.loads(((kit or KIT) / RELEASES).read_text(encoding="utf-8"))[0]["version"]
    except FileNotFoundError:
        return None


def compile_library(tree: Path) -> None:
    """Writes checked-hash bytecode of tree's lib/ for PATH's python3, which runs tree's scripts.
    Silent: a missing python3 or a failing compile costs a compile at each run."""
    python = shutil.which("python3")
    if not python:
        return
    command = [python, "-I", "-m", "compileall", "-q", "--invalidation-mode", "checked-hash"]
    with contextlib.suppress(OSError):
        subprocess.run([*command, str(tree / "lib")], capture_output=True)


@contextlib.contextmanager
def beside(folder: Path) -> Generator[Path]:
    """A temporary folder beside folder, for what is renamed into its place or out of it.
    Deletes those that a lost process left."""
    folder.parent.mkdir(parents=True, exist_ok=True)
    for left in folder.parent.glob(f"{PLACING}*"):
        with contextlib.suppress(FileNotFoundError):
            if left.stat().st_mtime < time.time() - PLACING_SECONDS:
                shutil.rmtree(left, ignore_errors=True)
    with tempfile.TemporaryDirectory(
        dir=folder.parent, prefix=PLACING, ignore_cleanup_errors=True
    ) as made:
        yield Path(made)


def replace(folder: Path, write: Callable[[Path], None], placed: Callable[[], bool]) -> None:
    """Has write make folder anew at a path beside it, then renames that into place.
    What was there, a file or a link too, goes,
    unless placed says that another process has put the wanted folder there meanwhile."""
    with beside(folder) as aside:
        made = aside / "made"
        write(made)
        for last in (False, True):
            try:
                os.rename(made, folder)
                break
            except OSError:
                if placed():
                    break
                if last:
                    raise
            with contextlib.suppress(FileNotFoundError):
                os.rename(folder, aside / "former")


def is_own_kit(root: Path) -> bool:
    return (root / COMMAND).is_file() and (root / layout.CONFIG).is_file()


def kit_primary(workspace: layout.Workspace) -> Path | None:
    """The first listed primary checkout of the kit; None where none is there."""
    primaries = (layout.path(workspace, repo) for repo in workspace.repos)
    return next((root for root in primaries if is_own_kit(root)), None)


def hook_place(directory: str | Path) -> layout.Place | None:
    """The workspace and checkout a git hook in directory serves; None where no workspace does.
    A linked worktree outside every workspace takes the one holding its repo's primary checkout,
    where git records the worktree at this folder; a copied or forged .git file takes none.
    Refuses in a moved worktree.
    As for git, a folder put at the recorded path with the worktree's .git file is the worktree."""
    root = layout.find_workspace(directory)
    if root is not None:
        return layout.place(layout.read_workspace(root), directory)
    checkout = layout.checkout_root(directory)
    root = layout.stray_workspace(checkout) if checkout else None
    if checkout is None or root is None:
        return None
    gitdir = layout.gitdir_of(checkout)
    assert gitdir is not None
    admin = gitdir.resolve()
    recorded = layout.recorded_path(admin)
    if admin.parent != layout.common_dir(admin) / "worktrees" or recorded is None:
        return None
    try:
        if not os.path.samefile(recorded, checkout):
            return None
    except FileNotFoundError:
        raise Failure(REPAIR) from None
    except OSError:
        return None
    workspace = layout.read_workspace(root)
    return layout.Place(workspace, checkout, layout.repo_of(workspace, admin))


def epc_argv() -> list[str]:
    """The command prefix running epc: PATH's, else this tree's."""
    found = shutil.which("epc")
    return [found] if found else [sys.executable, str(KIT / COMMAND)]


def kit_tree(directory: Path, command: str | None) -> Path:
    """The kit whose bin/epc runs command in directory: this one,
    but in a workspace that runs main the kit's primary checkout,
    and there for a hook in a checkout of the kit's repo that checkout.
    This one also runs, and reports what is wrong, where the workspace's config cannot be read
    or the checkout is missing."""
    place = None
    try:
        if command == HOOK:
            place = hook_place(directory)
            root = place.workspace.root if place else None
        else:
            root = layout.find_workspace(directory)
        workspace = layout.read_workspace(root) if root else None
    except (Failure, layout.LayoutError):
        return KIT
    if workspace is None or workspace.version != layout.MAIN:
        return KIT
    primary = kit_primary(workspace)
    if primary is None:
        return KIT
    own = place.root if place and place.repo == primary.name else None
    return own if own and is_own_kit(own) else primary


def run_kit(tree: Path, arguments: list[str]) -> NoReturn:
    """Runs the bin/epc of tree in this process's place."""
    command = tree / COMMAND
    sys.stdout.flush()
    try:
        os.execv(str(command), [str(command), *arguments])
    except OSError as error:
        raise Failure(f"cannot run {command}: {error.strerror}") from None


def serve_lock(arguments: list[str]) -> int:
    """Returns the refusal status for a call the lock refuses."""
    from . import lock

    split = arguments.index("--") if "--" in arguments else len(arguments)
    options, command = arguments[:split], arguments[split + 1 :]
    first = options[0] if options else None
    if first in ("-h", "--help"):
        print(LOCK_USAGE)
        return 0
    if first is None and command and command[0]:
        return lock.take(command)
    unknown_option = first is not None and first.startswith("-") and first != "-"
    print(LOCK_UNKNOWN.format(option=first) if unknown_option else LOCK_TAKES, file=sys.stderr)
    return lock.REFUSED


def print_version() -> int:
    """Reads only from disk."""
    import importlib.metadata

    try:
        print(f"epc {importlib.metadata.version('epicycle')}")
    except importlib.metadata.PackageNotFoundError:
        print(f"epc, from {Path(__file__).resolve().parent}")
    root = layout.find_workspace(Path.cwd())
    if root is not None:
        workspace = layout.read_workspace(root)
        if workspace.version == layout.MAIN:
            print(f"{root} runs {kit_primary(workspace) or 'no kit: its checkout is missing'}")
    return 0


def run_guard(command: str | Path, arguments: list[str]) -> int:
    """Any exit but 0 and 2 maps to 2, which blocks."""
    status = subprocess.run([str(command), *arguments]).returncode
    if status in (0, 2):
        return status
    print(f"epc: the guard exited {status} and fails closed", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    """The guard fails closed wherever its kit fails to run."""
    argv = sys.argv[1:] if argv is None else argv
    guarding = argv[:1] == [GUARD] and argv[1:] not in (["-h"], ["--help"])
    try:
        if argv == ["--version"]:
            return print_version()
        if argv[:1] == [LOCK]:
            return serve_lock(argv[1:])
        tree = kit_tree(Path.cwd(), argv[0] if argv else None)
        if guarding:
            return run_guard(tree / COMMAND, argv)
        run_kit(tree, argv)
    except (Failure, layout.LayoutError, OSError) as error:
        said = layout.os_reason(error) if isinstance(error, OSError) else error
        print(f"epc: {said}{' (the guard fails closed)' if guarding else ''}", file=sys.stderr)
        return 2 if guarding else 1
    except KeyboardInterrupt:
        return 130
