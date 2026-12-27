"""The kit that serves a command, its release, and the folders of a workspace that it replaces."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import environment
from . import layout

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Generator

# The kit this module is in: the installed one for the installed epc.
KIT = Path(__file__).resolve().parents[2]
COMMAND = Path("bin") / "epc"
# The folder of the kit in the installed package, as pyproject.toml names it.
PACKAGE = "epicycle_kit"
# The folders that replace writes in, beside a folder; one older than an hour lost its process.
PLACING = ".placing-"
PLACING_SECONDS = 3600
HOOK = "hook"
LOCK = "lock"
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
# The file that names the release of the workspace's copy of the kit.
SYNCED = f"{layout.LOCAL}/kit/release"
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


def installed_version(kit: Path) -> str | None:
    """The version of the installed package that holds kit; None for a checkout."""
    if kit.name != PACKAGE:
        return None
    from importlib import metadata

    found = metadata.distributions(name="epicycle", path=[str(kit.parent)])
    return next((package.version for package in found), None)


def own_release(kit: Path | None = None) -> str | None:
    """The release that kit, by default this one, is; None for a checkout
    and for a package built from any other commit."""
    version = f"v{installed_version(kit or KIT)}"
    return version if release_key(version) else None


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
    """The command prefix running this kit's bin/epc, which never asks for epc sync."""
    return [sys.executable, str(KIT / COMMAND)]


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


def run_checkout(argv: list[str]) -> int | None:
    """Runs argv with the kit's checkout that serves it; None where this kit does.
    The guard runs as a child, whose exit status is returned; any other command in this process.
    This kit serves lock and --version, whatever the checkout's commit knows of them."""
    name = argv[0] if argv else None
    if name in (LOCK, "--version"):
        return None
    try:
        directory = Path.cwd()
    except FileNotFoundError:
        gone = environment.copy().get("PWD", "")
        raise Failure(f"the current folder is gone: {gone}; cd into another") from None
    tree = kit_tree(directory, name)
    if tree == KIT:
        return None
    command = str(tree / COMMAND)
    try:
        if name == GUARD:
            return subprocess.run([command, *argv]).returncode
        os.execv(command, [command, *argv])
    except OSError as error:
        raise Failure(f"cannot run {command}: {error.strerror}") from None


def run_hook(arguments: list[str]) -> int:
    """Runs the hook that git's config names; refused outside a workspace.
    A hook this kit lacks passes, since another release may have written the entry.
    A push reads the config for the minimum version alone: a broken one leaves the push judged."""
    from . import config

    if not arguments:
        raise Failure("takes a hook's name")
    if hook_place(Path.cwd()) is None:
        raise Failure(HOOK_OUTSIDE)
    name, args = arguments[0], arguments[1:]
    if name not in ("pre-commit", "pre-push"):
        return 0
    if name == "pre-commit":
        from . import check

        return check.run()
    refused = config.checkout_too_new(config.checkout_root())
    if refused:
        raise Failure(refused)
    from . import hooks

    return hooks.pre_push(args, sys.stdin.read())


def print_version() -> int:
    version = installed_version(KIT)
    print(f"epc {version}" if version else f"epc, from {KIT}")
    return 0


def ask_sync() -> None:
    """Prints a line where the workspace's copy of the kit is of another release than this kit.
    A kit that is no release, as a checkout run by hand, asks for nothing."""
    try:
        root = layout.find_workspace(Path.cwd())
        held = (root / SYNCED).read_text(encoding="utf-8").strip() if root else None
    except (OSError, UnicodeDecodeError, layout.LayoutError):
        return
    own = own_release() if held else None
    if own and held != own:
        print(
            f"epc: the workspace's skills are of another release ({held}) than epc ({own}); "
            "run `epc sync`",
            file=sys.stderr,
        )
