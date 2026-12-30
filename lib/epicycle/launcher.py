"""The running kit and its release, and the git hooks it runs."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from . import environment
from . import layout

# The kit this module is in: the installed one for the installed epc.
KIT = Path(__file__).resolve().parents[2]
COMMAND = Path("bin") / "epc"
# The folder of the kit in the installed package, as pyproject.toml names it.
PACKAGE = "epicycle_kit"
# vMAJOR.MINOR.PATCH, or with rc<run number> the trial wheel of a release run, on no index.
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:rc([1-9][0-9]*))?")

OUTSIDE = "not in a workspace; run `epc setup`"
HOOK_OUTSIDE = (
    f"{OUTSIDE}, or remove the kit's hooks from this clone: "
    "run `git config --remove-section hook.epc-pre-commit`, "
    "then `git config --remove-section hook.epc-pre-push`"
)
# These also upgrade an epc that was installed at an exact version, unlike `pipx upgrade`.
UPGRADE = "run `pipx install --force epicycle` or `uv tool install --force epicycle`"
# The file that names the release of the workspace's copy of the kit.
SYNCED = f"{layout.LOCAL}/kit/release"
# What stands for the release of a kit that is none, and of a copy that is missing.
NO_RELEASE = "none"
REPAIR = "git records this worktree at another folder; run `git worktree repair` here"


class Failure(Exception):
    """A refusal; the command exits 1."""


def release_key(version: object) -> tuple[int, ...] | None:
    """The key that orders releases, a trial ahead of its release; None for no release."""
    match = RELEASE.fullmatch(version) if isinstance(version, str) else None
    if not match:
        return None
    *numbers, trial = match.groups()
    return (*map(int, numbers), *((0, int(trial)) if trial else (1,)))


def installed_version() -> str | None:
    """The version of the installed package that holds this kit; None for a checkout."""
    if KIT.name != PACKAGE:
        return None
    from importlib import metadata

    found = metadata.distributions(name="epicycle", path=[str(KIT.parent)])
    return next((package.version for package in found), None)


def own_release() -> str | None:
    """The release that this kit is; None for a checkout
    and for a package built from any other commit."""
    version = f"v{installed_version()}"
    return version if release_key(version) else None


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


def refuse_gone_folder() -> None:
    """Refuses where the current folder no longer exists."""
    try:
        Path.cwd()
    except FileNotFoundError:
        from . import style

        gone = environment.copy().get("PWD", "")
        named = f" {style.escaped(gone)}" if gone else ""
        raise Failure(f"the current folder{named} is gone; cd to another folder") from None


def run_hook(arguments: list[str]) -> int:
    """Runs the hook that git's config names; refused outside a workspace.
    A hook this kit lacks passes, since another release may have written the entry.
    A push reads the config for the minimum version alone: a broken one leaves the push judged."""
    from . import config

    if not arguments:
        raise Failure("give the name of a hook")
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
    version = installed_version()
    print(f"epc {version}" if version else f"epc, from {KIT}")
    return 0


def ask_sync() -> None:
    """Prints a line where the workspace's copy of the kit is missing or of another release
    than this kit. Asks for nothing where this kit is no release."""
    own = own_release()
    try:
        root = layout.find_workspace(Path.cwd()) if own else None
        if root is None:
            return
        synced = root / SYNCED
        held = synced.read_text(encoding="utf-8").strip() if synced.is_file() else NO_RELEASE
    except (OSError, UnicodeDecodeError, layout.LayoutError):
        return
    if held != own:
        source = "no release" if held == NO_RELEASE else held
        print(
            f"epc: the workspace's skills are from {source}, but epc is {own}; run `epc sync`",
            file=sys.stderr,
        )
