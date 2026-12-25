"""`epc convert`: builds a workspace around checkouts in place, or joins checkouts to one."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Sequence
from pathlib import Path

from . import config
from . import harness
from . import hooks
from . import launcher
from . import layout
from . import sync
from . import worktree
from .git import Failure
from .git import branch_config
from .git import git
from .git import is_ancestor
from .git import is_bare
from .git import read_git
from .workspace import CONFIG
from .workspace import Spec
from .workspace import add_to_config
from .workspace import drop_folder
from .workspace import finish
from .workspace import folder_clash
from .workspace import is_relative_path
from .workspace import local_pin
from .workspace import merged_config
from .workspace import repo_name
from .workspace import resolved_pin
from .workspace import same_path
from .workspace import setup
from .workspace import spec
from .workspace import url_key
from .workspace import work_branch_line
from .workspace import write_config


class Move:
    """A rename of the conversion: a checkout it places.

    name    the repo's name in the workspace config
    source  where the checkout sits
    target  its final path; source where it stays
    """

    def __init__(self, name: str, source: Path, target: Path) -> None:
        self.name, self.source, self.target = name, source, target

    @property
    def moves(self) -> bool:
        return self.source != self.target


class Refusal:
    """A reason the conversion cannot run, with its fix.

    user  the user applies the fix: it moves, renames or finishes the user's work, or takes a value
          only the user knows; else the agent applies it
    """

    def __init__(self, reason: str, fix: str, user: bool = False) -> None:
        self.reason, self.fix, self.user = reason, fix, user

    def __str__(self) -> str:
        return f"{self.reason}; {self.fix}"


class NoOrigin(Failure):
    """A repo has no origin remote."""

    def __init__(self, checkout: str | Path) -> None:
        self.reason = f"{checkout} has no origin"
        self.fix = f"run `git -C {shlex.quote(str(checkout))} remote add origin <url>`"
        super().__init__(f"{self.reason}; {self.fix}")


def failure_refusal(error: Exception) -> Refusal:
    """The refusal of a failure of git."""
    if isinstance(error, NoOrigin):
        return Refusal(error.reason, error.fix, True)
    return Refusal(str(error), "fix what git names, then convert")


def name_refusal(error: Failure) -> Refusal:
    """The refusal of a checkout whose origin gives no repo name."""
    if isinstance(error, NoOrigin):
        return failure_refusal(error)
    return Refusal(str(error), NAMES_FIX, True)


class Journal:
    """The changes a run made, each recorded before it is made with its undo,
    undone in reverse order."""

    def __init__(self) -> None:
        self.steps = []  # (undo, label, renamed): undo holds where the change was never made
        self.first = {}  # path a rename moved something to -> where that first sat

    def step(self, undo: Callable[[], object], label: str) -> None:
        """Records a change about to be made, undone by calling undo; label names the change,
        which stays where undo fails.
        A signal interrupting caught stops the run here."""
        raise_caught()
        self.steps.append((undo, label, False))

    def rename(self, source: Path, target: Path) -> None:
        raise_caught()
        first = self.first.get(source, source)
        self.first[target] = first
        self.steps.append((lambda: rename_back(source, target), f"{first} sits at {target}", True))
        os.rename(source, target)

    def mkdir(self, folder: Path) -> None:
        raise_caught()
        self.steps.append((lambda: rmdir_made(folder), f"{folder} stays", False))
        folder.mkdir()

    def makedirs(self, folder: Path) -> None:
        missing = [folder, *folder.parents]
        missing = missing[: next(i for i, f in enumerate(missing) if f.exists())]
        for found in reversed(missing):
            self.mkdir(found)

    def rollback(self) -> list[str]:
        """Undoes every step; returns the label of each one whose undo fails,
        a rename's "<path> sits at <where>", any other's with its error."""
        stuck = []
        for undo, label, renamed in reversed(self.steps):
            try:
                undo()
            except Exception as error:
                stuck.append(label if renamed else f"{label} ({error})")
        self.steps, self.first = [], {}
        return stuck


def rename_back(source: Path, target: Path) -> None:
    """Undoes the rename of source to target: none where target is absent, the rename never made;
    an OSError where source exists again beside it."""
    if not os.path.lexists(target):
        return
    if os.path.lexists(source):
        raise FileExistsError(source)
    os.rename(target, source)


def rmdir_made(folder: Path) -> None:
    with contextlib.suppress(OSError):
        folder.rmdir()


def is_primary(folder: Path) -> bool:
    return (folder / ".git").is_dir()


def origin_of(checkout: str | Path) -> str:
    try:
        return git("remote", "get-url", "origin", cwd=checkout)
    except Failure:
        raise NoOrigin(checkout) from None


def remotes_of(checkout: str | Path) -> dict[str, str]:
    remotes = {"origin": origin_of(checkout)}
    for remote in git("remote", cwd=checkout).splitlines():
        remotes.setdefault(remote, git("remote", "get-url", remote, cwd=checkout))
    return remotes


def relative_remotes(checkout: Path, remotes: dict[str, str]) -> list[tuple[str, str, Path]]:
    return [
        (name, url, (checkout / url).resolve())
        for name, url in remotes.items()
        if is_relative_path(url)
    ]


# The fix of a name two checkouts take, or one the layout takes none of.
NAMES_FIX = (
    "run `epc convert <name>=<path>`; for several checkouts, name each and add "
    "`--dir <the workspace's folder>`"
)


def fresh_fix(clone: Path, project: Path) -> str:
    """The fix of a repo convert cannot move, the bare repo or checkout clone of the project
    in the folder project.
    It takes the workspace as a condition, as one workspace takes several such repos."""
    quoted = shlex.quote(str(clone))
    push, origin = "", "<its origin's URL>"
    if not read_git("remote", "get-url", "origin", cwd=clone):
        push = f"run `git -C {quoted} push <url> --all` to push its branches to a new repo, then "
        origin = "<url>"
    return (
        f"{push}in a workspace outside {project} (`epc init <new folder>` makes one), "
        f"run `epc repo add {origin}`, then "
        f"`epc repo combine {quoted} --repo <the name that prints>`; "
        "add each other checkout with `epc convert <path> --dir <that workspace>`, "
        "then run `epc setup` in that workspace"
    )


def bare_repo(top: Path | None, target: Path) -> Path | None:
    """The bare repo of the checkout at top, or where top is None, target where it is one."""
    if top is None:
        common = target
    else:
        gitdir = layout.gitdir_of(top)
        common = layout.common_dir(gitdir) if gitdir else None
    return common if common is not None and is_bare(common) else None


def bare_refusal(common: Path, checkout: Path | None) -> Refusal:
    """The one refusal of the bare repo common and its worktrees,
    where checkout is the worktree of it that was named, None where the bare repo itself was."""
    project = common.parent if checkout else common
    trees = []
    with contextlib.suppress(Failure):
        trees = [str(found.path) for found in worktree_list(common)]
    held = f" (its worktrees: {', '.join(trees)})" if trees else ""
    reason = f"{common} is a bare repo, which convert cannot move{held}"
    return Refusal(reason, fresh_fix(common, project), True)


def no_primary(top: Path) -> Refusal:
    """The refusal of the checkout at top whose .git is a file: a linked worktree names its primary,
    or the move into the workspace its primary sits in."""
    gitdir = layout.gitdir_of(top)
    common = layout.common_dir(gitdir) if gitdir else None
    if (
        gitdir
        and common
        and common.name == ".git"
        and gitdir.parent == common / "worktrees"
        and is_primary(common.parent)
    ):
        held = layout.find_workspace(common.parent)
        if held:
            return Refusal(
                f"{top} is a linked worktree of the workspace {held}",
                f"run `epc convert --worktrees {shlex.quote(str(held))}`",
                user=True,
            )
        return Refusal(
            f"{top} is a linked worktree", f"run `epc convert {shlex.quote(str(common.parent))}`"
        )
    return Refusal(
        f"{top} is no primary checkout, which convert cannot move: its .git is a file",
        fresh_fix(top, top.parent),
        True,
    )


def repo_folders(folder: Path) -> list[Path]:
    """The folders a folder of checkouts holds its repos in: its subfolders, and those of its main
    where that is no checkout, dotfiles aside."""
    main = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    return held + ([] if is_primary(main) else layout.subfolders(main, dot=False))


def held_checkouts(folder: Path) -> list[Path]:
    return [found for found in repo_folders(folder) if is_primary(found)]


def held_bare(sub: Path, project: Path) -> Refusal | None:
    """The refusal of the bare repo sub is, or holds a worktree of."""
    common = bare_repo(sub if (sub / ".git").exists() else None, sub)
    return bare_refusal(common, project) if common else None


def bare_in_folder(folder: Path) -> list[Refusal]:
    """The refusal of each bare repo folder holds, or holds a worktree of."""
    found = (held_bare(sub, folder) for sub in repo_folders(folder))
    return list({str(refusal): refusal for refusal in found if refusal}.values())


def move_worktree(folder: Path, sub: Path) -> str | None:
    """The fix moving the linked worktree sub out of folder; None where sub is none."""
    gitdir = layout.gitdir_of(sub)
    if gitdir is None or not layout.is_linked(gitdir):
        return None
    common = layout.common_dir(gitdir)
    repo = common.parent if common.name == ".git" else common
    return (
        f"run `git -C {shlex.quote(str(repo))} worktree move {shlex.quote(str(sub))} <new path>`, "
        f"with <new path> outside {folder}, then convert"
    )


def folder_refusals(root: Path) -> list[Refusal]:
    """The Refusal of root as a workspace folder, a bare repo or inside one,
    or of its main, a bare repo, a checkout whose .git is a file
    or a symlink to no primary checkout."""
    held = next((folder for folder in (root, *root.parents) if is_bare(folder)), None)
    if held:
        named = f"{root} is a bare repo" if held == root else f"{root} sits in the bare repo {held}"
        return [Refusal(named, f"name a folder outside {held}: --dir <dir>", True)]
    main = root / layout.PRIMARY
    if main.is_symlink() and not is_primary(main):
        away = f"move {main} out of {root}, then convert"
        return [Refusal(f"{main} is a symlink to no primary checkout", away, True)]
    refused = held_bare(main, root)
    if refused is None and (main / ".git").is_file():
        refused = Refusal(
            f"{main} is no primary checkout: its .git is a file",
            move_worktree(root, main) or fresh_fix(main, root),
            True,
        )
    return [refused] if refused else []


def in_place(target: Path, name: str | None = None) -> tuple[Path, list[Move], list[Refusal]]:
    """(the workspace root, a Move per primary checkout, the Refusals found).
    Converts the checkout holding target in place, named name where given,
    or the folder of checkouts target."""
    top = layout.checkout_root(target)
    common = bare_repo(top, target)
    if common:
        return top or target, [], [bare_refusal(common, top)]
    if top:
        if not is_primary(top):
            return top, [], [no_primary(top)]
        held = held_checkouts(target) if target != top else []
        if held:
            return (
                top,
                [],
                [
                    Refusal(
                        f"{target} sits in the checkout {top} and holds checkouts of its own: "
                        f"{', '.join(f.name for f in held)}",
                        f"to convert the checkout, run `epc convert {shlex.quote(str(top))}`; to convert the folder of "
                        f"checkouts, run `GIT_CEILING_DIRECTORIES={shlex.quote(str(target.parent))} epc convert {shlex.quote(str(target))}`",
                    )
                ],
            )
        try:
            name = name or repo_name(origin_of(top))
        except Failure as error:
            return top, [], [name_refusal(error)]
        return top, [Move(name, top, top / layout.PRIMARY / name)], []
    main = target / layout.PRIMARY
    refusals = bare_in_folder(target) + folder_refusals(target)
    if refusals:
        return target, [], refusals
    held = held_checkouts(target)
    if not held:
        return (
            target,
            [],
            [
                Refusal(
                    f"{target} is no git checkout and holds none",
                    "name a checkout or a folder of checkouts, or run `epc clone <url>`",
                )
            ],
        )
    return target, first_into_main([Move(f.name, f, main / f.name) for f in held], main), []


def first_into_main(moves: list[Move], main: Path) -> list[Move]:
    """moves, the move of a checkout at main first: it moves into itself,
    emptying the folder the others move into."""
    return sorted(moves, key=lambda move: move.source != main)


class Listed:
    """A linked worktree as git lists it.

    path      where git records it
    branch    its branch; None where detached
    lock      its lock reason, "" for a lock without one; None where unlocked
    prunable  git reads it as missing
    """

    def __init__(self, path: Path) -> None:
        self.path, self.branch, self.lock, self.prunable = path, None, None, False


def worktree_list(checkout: str | Path) -> list[Listed]:
    """A Listed per linked worktree of the repo of checkout, its primary checkout."""
    run = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=checkout,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    if run.returncode != 0:
        raise Failure(f"git worktree list in {checkout}: {run.stderr.strip()}")
    out, entry = [], None
    for field in run.stdout.split("\0"):
        if field.startswith("worktree "):
            entry = Listed(Path(field[len("worktree ") :]))
        elif not field:
            if entry is not None:
                out.append(entry)
            entry = None
        else:
            assert entry is not None
            if field.startswith("branch refs/heads/"):
                entry.branch = field[len("branch refs/heads/") :]
            elif field == "locked" or field.startswith("locked "):
                entry.lock = field[len("locked ") :]
            elif field == "prunable" or field.startswith("prunable "):
                entry.prunable = True
    return [found for found in out if found.path.resolve() != Path(checkout).resolve()]


# Files in a worktree's git dir while an operation is under way.
OPERATIONS = {
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase",
    "MERGE_HEAD": "a merge",
    "BISECT_LOG": "a bisect",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
}


def operation_branch(git_dir: Path) -> str | None:
    """The branch an operation detached in the checkout whose git dir is git_dir:
    a rebase's or a bisect's; None for none."""
    for name, prefix in (
        ("rebase-merge/head-name", "refs/heads/"),
        ("rebase-apply/head-name", "refs/heads/"),
        ("BISECT_START", ""),
    ):
        try:
            text = (git_dir / name).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        if text.startswith(prefix) and text != prefix:
            return text[len(prefix) :]
    return None


def in_progress(git_dir: Path) -> list[str]:
    return sorted({name for path, name in OPERATIONS.items() if (git_dir / path).exists()})


def shared_refusals(moves: list[Move]) -> tuple[list[Refusal], list[Refusal]]:
    """(the Refusals of origins the config would list twice: of clones of one repo among moves,
    and of one relative path to two repos;
    those of other checkouts that go to one folder)."""
    origins: dict[str, list[tuple[str, Move]]] = {}
    for move in moves:
        url = read_git("remote", "get-url", "origin", cwd=move.source)
        if url:
            origins.setdefault(url_key(url, move.source), []).append((url, move))
    groups = [group for group in origins.values() if len(group) > 1]
    clones = [
        Refusal(
            f"{', '.join(str(move.source) for _, move in group)} are clones of {group[0][0]}",
            "run `epc convert <path>... --dir <the workspace's folder>` with one checkout of "
            "each repo, then there `epc repo combine <each other clone> --repo <its repo's name>`",
            user=True,
        )
        for group in groups
    ]
    written: dict[str, dict[str, Path]] = {}  # URL -> key -> a checkout with that origin
    for key, group in origins.items():
        for url, move in group:
            written.setdefault(url, {})[key] = move.source
    relative = [
        Refusal(
            f"{' and '.join(map(str, found.values()))} have the origin {url}, "
            "another repo from each",
            "run `git -C <path> remote set-url origin <absolute path>`",
            user=True,
        )
        for url, found in written.items()
        if len(found) > 1
    ]
    cloned = {move.source for group in groups for _, move in group}
    targets: dict[Path, list[str]] = {}
    for move in moves:
        if move.source not in cloned:
            targets.setdefault(move.target, []).append(str(move.source))
    twins = [
        Refusal(f"{' and '.join(found)} each go to {target}", NAMES_FIX, True)
        for target, found in targets.items()
        if len(found) > 1
    ]
    return clones + relative, twins


def move_refusals(moves: list[Move]) -> list[Refusal]:
    out = []
    for move in moves:
        gitdir = layout.gitdir_of(move.source)
        out += [
            Refusal(
                f"{move.source} is in the middle of {name}",
                f"finish or abort the {name[2:]}, then convert",
                user=True,
            )
            for name in (in_progress(gitdir) if gitdir else [])
        ]
    for move in moves:
        out += [
            refusal
            for refusal in (parked_refusal(move), filesystem_refusal(move.source, move))
            if refusal
        ]
    return out


def parked_refusal(move: Move) -> Refusal | None:
    parked = aside(move.source)
    if (
        move.moves
        and move.source in move.target.parents
        and (parked.exists() or parked.is_symlink())
    ):
        return Refusal(f"{parked} exists", "move it aside, then convert", user=True)
    return None


def filesystem_refusal(path: Path, move: Move) -> Refusal | None:
    existing = next(folder for folder in move.target.parents if folder.exists())
    if move.moves and path.stat().st_dev != existing.stat().st_dev:
        return Refusal(
            f"{path} sits on another filesystem than {move.target}",
            f"move it to {existing}'s filesystem, or pick a --dir on its own, then convert",
            user=True,
        )
    return None


def placement_refusals(move: Move, moves: list[Move]) -> list[Refusal]:
    """Each Refusal of the primary checkout of move taking its place: its target taken,
    outside the source of each of moves, which empties as it moves,
    its own epicycle.json or a hook of its own refused."""
    out = []
    if move.moves and taken(move.target, moves):
        out.append(Refusal(f"{move.target} exists", "move it aside, then convert", user=True))
    if (move.source / CONFIG).is_file():
        try:
            config.load(move.source)
            own = hooks.own_hook(move.source)
        except config.ConfigError as error:
            fix = f"edit {move.source / CONFIG}, then convert"
            return out + [Refusal(str(error), fix, user=True)]
        if own:
            out.append(
                Refusal(
                    f"{own} is a hook of the repo's own", "move it aside, then convert", user=True
                )
            )
    return out


def taken(target: Path, moves: Iterable[Move]) -> bool:
    """Whether something sits at target that stays there;
    the source of a move among moves holding target empties as it moves."""
    held = target.exists() or target.is_symlink()
    return held and not any(move.moves and move.source in target.parents for move in moves)


class Worktree(Move):
    """A linked worktree of a repo of the conversion, placed.

    path     where git records it
    branch   its branch, or the branch a rebase or bisect detached; None where detached
    lock     its lock reason, "" for a lock without one; None where unlocked
    home     its primary checkout's path before the moves
    primary  its primary checkout's final path
    source   where it sits once its primary has moved
    target   its place in the layout; source where it stays
    outside  sits outside the layout: a move places it, or a refusal names why none can
    missing  git records it at a path that holds nothing
    """

    def __init__(
        self, name: str, listed: Listed, home: Path, primary: Path, source: Path, missing: bool
    ) -> None:
        super().__init__(name, source, source)
        self.path, self.branch, self.lock = listed.path, listed.branch, listed.lock
        self.home, self.primary, self.missing, self.outside = home, primary, missing, False

    @property
    def peer(self) -> bool:
        return self.lock == layout.PEER_LOCK

    @property
    def shifts(self) -> bool:
        return self.path != self.target


def at_place(root: Path, names: Iterable[str], name: str, path: Path, branch: str | None) -> bool:
    """Whether path is a place of the repo name: outside .tasks, a worktree holding a branch
    is at its place in that branch's folder alone."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    laid, folder, task = layout.laid_out(layout.Workspace(root, dict.fromkeys(names)), parts)
    return laid == name and (task is not None or branch is None or folder == branch)


def branch_folder(root: Path, name: str, path: Path) -> str | None:
    """The branch folder of a worktree of the repo name at path; None where path is no place."""
    if root not in path.parents:
        return None
    workspace = layout.Workspace(root, {name: None})
    return layout.laid_out(workspace, path.relative_to(root).parts)[1]


def place_worktrees(
    root: Path, names: set[str], move: Move, listed: list[Listed], stale: dict[Path, Path]
) -> list[Worktree]:
    """A Worktree per Listed of listed, the linked worktrees of the primary checkout of move,
    each placed in the workspace at root holding the repos names:
    a peer and one at a place of the layout stay;
    any other one takes its branch folder, where it has one.
    stale: path git records -> the place of the layout holding that worktree."""
    out = []
    for found in listed:
        source = stale.get(found.path) or moved_path(found.path, [move])
        missing = found.path not in stale and not found.path.exists()
        tree = Worktree(move.name, found, move.source, move.target, source, missing)
        if tree.peer or at_place(root, names, move.name, source, tree.branch):
            out.append(tree)
            continue
        tree.outside = True
        if tree.branch is None and not missing:
            gitdir = layout.gitdir_of(found.path)
            tree.branch = operation_branch(gitdir) if gitdir else None
        if not missing and tree.branch:
            with contextlib.suppress(layout.LayoutError):
                tree.target = layout.folder(layout.Workspace(root, {}), tree.branch) / move.name
        out.append(tree)
    return out


def inner_first(worktrees: Iterable[Worktree]) -> list[Worktree]:
    """worktrees, each one nested in another before it:
    an inner worktree moves out of its outer one's folder
    while that folder sits where the plan read it."""
    return sorted(worktrees, key=lambda tree: -len(tree.path.parts))


def by_hand(outer: Worktree, worktrees: list[Worktree]) -> str:
    """The fix moving by hand the innermost worktree at or under outer:
    a folder moved with a worktree in it cuts that one off."""
    inside = [t for t in worktrees if not t.missing and outer.path in t.path.parents]
    tree = max(inside, key=lambda t: len(t.path.parts), default=outer)
    return (
        f"run `mv {shlex.quote(str(tree.path))} <new path>`, then "
        f"`git -C {shlex.quote(str(tree.home))} worktree repair <new path>`, with submodules also "
        "`git -C <new path> submodule absorbgitdirs`, then convert"
    )


def worktree_refusals(
    root: Path | None,
    worktrees: list[Worktree],
    moves: list[Move],
    standing: Iterable[str],
) -> list[Refusal]:
    """Each Refusal of the linked worktrees: one outside the layout that cannot take a place,
    one missing where another of its repo moves, one that moves locked or mid-operation,
    two of one repo on one branch, a place taken,
    a move across filesystems,
    a branch folder folder_clash refuses.
    moves: the primary checkouts'.
    standing: the branch folders of the workspace's other worktrees."""
    out = []
    targets = {(tree.name, tree.target) for tree in worktrees if tree.moves}
    for tree in worktrees:
        # git would hold two records for one path.
        if tree.missing and (tree.outside or (tree.name, tree.path) in targets):
            force = "" if tree.lock is None else "-f -f "
            out.append(
                Refusal(
                    f"the worktree {tree.path} is missing",
                    f"bring it back, or run `git -C {shlex.quote(str(tree.home))} worktree remove "
                    f"{force}{shlex.quote(str(tree.path))}`; then convert",
                    user=True,
                )
            )
        elif tree.outside and tree.branch is None:
            out.append(
                Refusal(
                    f"the worktree {tree.path} is detached, and a branch names its folder",
                    f"run `git -C {shlex.quote(str(tree.path))} switch -c <branch>`; then convert",
                    user=True,
                )
            )
        elif tree.outside and not tree.moves:
            out.append(
                Refusal(
                    f"the branch {tree.branch} of the worktree {tree.path} takes a folder the layout "
                    "keeps",
                    f"run `git -C {shlex.quote(str(tree.path))} branch -m <type>/<slug>`; then convert",
                    user=True,
                )
            )
        if tree.missing or not tree.shifts:
            continue
        if tree.lock is not None and not tree.peer:
            out.append(
                Refusal(
                    f"the worktree {tree.path} is locked{f' ({tree.lock})' if tree.lock else ''}",
                    f"{worktree.unlock_step(tree.home, tree.path)}; then convert",
                    user=True,
                )
            )
        gitdir = layout.gitdir_of(tree.path)
        out += [
            Refusal(
                f"the worktree {tree.path} is in the middle of {name}",
                f"finish or abort the {name[2:]}, then convert",
                user=True,
            )
            for name in (in_progress(gitdir) if gitdir else [])
        ]
    moving = [tree for tree in worktrees if tree.moves]
    groups = {}
    for tree in moving:
        groups.setdefault((tree.name, tree.branch), []).append(tree)
    for (_, branch), group in groups.items():
        if len(group) > 1:
            paths = " and ".join(str(tree.path) for tree in group)
            out.append(
                Refusal(
                    f"the worktrees {paths} hold the one branch {branch}",
                    "run `git -C <worktree> switch -c <type>/<slug>` for one; then convert",
                    user=True,
                )
            )
    carried = [move.source for move in moves if move.moves] + [tree.source for tree in worktrees]

    # Judging against the earlier worktrees alone refuses a clashing pair once.
    folders = list(standing)
    if root is not None:
        for tree in worktrees:
            if not tree.moves and not tree.missing:
                folder = branch_folder(root, tree.name, tree.source)
                folders += [folder] if folder else []
    for tree in moving:
        out += [
            Refusal(
                f"the worktree {other.path} sits in the worktree {tree.path}, which moves, while it stays",
                by_hand(other, worktrees),
                user=True,
            )
            for other in worktrees
            if other is not tree and not other.moves and tree.path in other.path.parents
        ]
        assert root is not None and tree.branch is not None
        found = folder_clash(root, tree.branch, folders, lambda path: within(path, carried))
        folders.append(tree.branch)
        if found:
            clash, on_disk = found
            rename = f"run `git -C {shlex.quote(str(tree.path))} branch -m <type>/<slug>`"
            out.append(
                Refusal(
                    f"the folder of the branch {tree.branch} of the worktree {tree.path} clashes "
                    f"with {clash}",
                    f"{'move it aside, or ' if on_disk else ''}{rename}; then convert",
                    user=True,
                )
            )
        holder = next(
            (
                other
                for other in worktrees
                if other is not tree
                and not other.missing
                and (other.source == tree.target or other.source in tree.target.parents)
            ),
            None,
        )
        if holder is not None:
            out.append(
                Refusal(
                    f"{tree.target} lies in the worktree {holder.path}",
                    by_hand(holder, worktrees),
                    user=True,
                )
            )
        elif tree.source not in tree.target.parents and taken(tree.target, moves):
            out.append(Refusal(f"{tree.target} exists", "move it aside, then convert", user=True))
        out += [
            refusal
            for refusal in (parked_refusal(tree), filesystem_refusal(tree.path, tree))
            if refusal
        ]
    return out


def within(path: str | Path, folders: Iterable[str | Path]) -> bool:
    path = Path(path)
    return any(same_path(held, folder) for held in (path, *path.parents) for folder in folders)


def default_or_head_branch(checkout: str | Path) -> str | None:
    head = read_git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", cwd=checkout)
    if head and head.startswith("origin/"):
        return head[len("origin/") :]
    return read_git("symbolic-ref", "-q", "--short", "HEAD", cwd=checkout) or None


def suggested_base(
    checkout: str | Path, branch: str, others: Iterable[str], placed: Collection[str]
) -> tuple[str, str] | None:
    """(base, start) of the feature branch in the repo of checkout: the default branch,
    or the branch among others whose head is the nearest ancestor of branch's, one of placed,
    already at its place, taken at an equal head; start, the merge base of branch and base.
    None where git reads no default branch."""
    default = default_or_head_branch(checkout)
    if default is None or default == branch:
        return None
    ref = (
        default
        if read_git("rev-parse", "-q", "--verify", f"refs/heads/{default}", cwd=checkout)
        else f"origin/{default}"
    )
    count = read_git("rev-list", "--count", f"{ref}..{branch}", cwd=checkout)
    if count is None:
        return None
    best, ref, distance = default, ref, int(count)
    head = read_git("rev-parse", branch, cwd=checkout)
    for other in others:
        if other in (branch, default) or (
            other not in placed and read_git("rev-parse", other, cwd=checkout) == head
        ):
            continue
        if not is_ancestor(checkout, other, branch):
            continue
        found = int(read_git("rev-list", "--count", f"{other}..{branch}", cwd=checkout) or distance)
        if found < distance:
            best, ref, distance = other, other, found
    start = read_git("merge-base", branch, ref, cwd=checkout)
    return (best, start) if start else None


def base_lines(worktrees: list[Worktree], linked: list[Worktree]) -> list[str]:
    """The suggested base and start of each feature the worktrees, moving, become,
    with the git config commands setting them; a branch holding a base already takes none.
    A feature suggested origin's default branch takes its start alone, where it holds none.
    linked: every linked worktree of their repos, whose branches are the candidate bases."""
    out = []
    for tree in worktrees:
        assert tree.branch is not None
        key = f"branch.{tree.branch}.{worktree.BASE_KEY}"
        if branch_config(tree.home, tree.branch, worktree.BASE_KEY) is not None:
            continue
        others = [
            other.branch
            for other in linked
            if other.name == tree.name
            and other.branch
            and not other.peer
            and layout.TASKS not in Path(other.target).parts
        ]
        placed = [
            other.branch
            for other in linked
            if other.name == tree.name and other.branch and not other.moves
        ]
        found = suggested_base(tree.home, tree.branch, others, placed)
        if found is None:
            continue
        base, start = found
        default = base == sync.origin_default(tree.home)
        if default and branch_config(tree.home, tree.branch, worktree.START_KEY) is not None:
            continue
        config_set = f"git -C {shlex.quote(str(tree.primary))} config"
        start_key = shlex.quote(f"branch.{tree.branch}.{worktree.START_KEY}")
        commands = [] if default else [f"{config_set} {shlex.quote(key)} {shlex.quote(base)}"]
        commands.append(f"{config_set} {start_key} {start}")
        named = "" if default else f"base {base}, "
        out.append(
            f"the feature {tree.branch} of {tree.name}: {named}start {start[:12]}; run "
            f"`{' && '.join(commands)}`"
        )
    return out


def holders(folder: Path) -> list[tuple[str | None, str | None]]:
    """(pid, command) of each other process whose working directory sits in folder,
    as lsof reports it; none where lsof is missing."""
    try:
        run = subprocess.run(
            ["lsof", "-w", "-b", "-d", "cwd", "-F", "pcn"],
            cwd="/",
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    out, pid, command = [], None, None
    for line in run.stdout.splitlines():
        if line.startswith("p"):
            pid, command = line[1:], None
        elif line.startswith("c"):
            command = line[1:]
        elif line.startswith("n") and pid != str(os.getpid()):
            path = Path(line[1:])
            if path == folder or folder in path.parents:
                out.append((pid, command))
    return out


def aside(source: Path) -> Path:
    return source.parent / f".{source.name}.epicycle-move"


def move_one(move: Move, journal: Journal) -> None:
    """Moves the checkout of move to its target, journaled:
    into a folder of its own through a temporary sibling name, else by one rename."""
    if not move.moves:
        return
    if move.source in move.target.parents:
        mode = move.source.stat().st_mode & 0o7777
        parked = aside(move.source)
        journal.rename(move.source, parked)
        journal.makedirs(move.target.parent)
        move.source.chmod(mode)
        journal.rename(parked, move.target)
    else:
        journal.makedirs(move.target.parent)
        journal.rename(move.source, move.target)


def undone(journal: Journal, error: BaseException) -> Failure | None:
    """Undoes journal after error; the Failure naming what stays changed,
    or where error is an OSError or a Failure, that nothing moved;
    None for an interrupt undone whole."""
    stuck = journal.rollback()
    if stuck:
        return Failure(
            f"cannot move the checkouts ({str(error) or type(error).__name__}), and these stay moved: "
            + "; ".join(stuck)
        )
    if isinstance(error, (OSError, Failure)):
        return Failure(f"cannot move the checkouts, and moved none: {error}")
    return None


def place(moves: list[Move], strays: list[Worktree], linked: dict[str, list[Worktree]]) -> None:
    """Moves the primary checkouts of moves and the strays, repairs each primary's linked worktrees,
    rewrites the links of their submodules
    and checks that git reads each submodule and lists each moved worktree at its place.
    linked: repo name -> its Worktrees.
    One Journal holds it all: any failure or interrupt undoes every step, the repairs included;
    interrupting holds a signal to the next step."""
    journal = Journal()
    with interrupting():
        try:
            submodules = [
                found
                for move in moves
                for git_dir in submodule_git_dirs(move.source)
                if (found := submodule_at(git_dir))
            ]
            for move in moves:
                present = [
                    tree.path
                    for tree in linked.get(move.name, [])
                    if not tree.missing and tree.path.exists()
                ]
                if present:
                    journal.step(
                        lambda home=move.source, present=present, links=worktree_links(move.source, present): (
                            restore(home, present, links)
                        ),
                        f"the linked worktrees of {move.source} need a repair: run `git -C {shlex.quote(str(move.source))} worktree repair`",
                    )
            for move in [*moves, *strays]:
                move_one(move, journal)
            for move in moves:
                repair(
                    move.target,
                    [tree.target for tree in linked.get(move.name, []) if tree.target.exists()],
                )
            for submodule in submodules:
                submodule.relink([*moves, *strays], journal)
            for submodule in submodules:
                submodule.check([*moves, *strays])
            problems = [
                problem
                for move in moves
                for problem in misplaced(move.target, linked.get(move.name, []))
            ]
            if problems:
                raise Failure("; ".join(problems))
            raise_caught()
        except BaseException as error:
            failure = undone(journal, error)
            if failure is None:
                raise
            raise failure from error


# Signals caught while interrupts are held, raised as KeyboardInterrupt at the next journal step
# or when the outermost hold ends; HOLDING counts the holds.
CAUGHT, HOLDING = [], [0]


@contextlib.contextmanager
def interrupting() -> Generator[None]:
    """Records SIGINT, SIGTERM and SIGHUP while it holds, so a running git finishes its write;
    the next journal step raises KeyboardInterrupt for them, and the journal rolls back;
    one held as the outermost ends, past every step, it raises there.
    Outside the main thread it changes nothing."""
    names = [name for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
    try:
        held = {
            name: signal.signal(getattr(signal, name), lambda signum, frame: CAUGHT.append(signum))
            for name in names
        }
    except ValueError:
        held = {}
    HOLDING[0] += 1
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        HOLDING[0] -= 1
        for name, handler in held.items():
            signal.signal(getattr(signal, name), handler)
        if not HOLDING[0] and failed:
            CAUGHT.clear()
    if not HOLDING[0]:
        raise_caught()


def raise_caught() -> None:
    if CAUGHT:
        CAUGHT.clear()
        raise KeyboardInterrupt


def repair(primary: str | Path, paths: Iterable[str | Path]) -> None:
    run = subprocess.run(
        ["git", "worktree", "repair", *map(str, paths)],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    for line in run.stderr.strip().splitlines() if run.returncode != 0 else []:
        print(f"epc: warning: git worktree repair: {line}", file=sys.stderr)


SUBMODULE_STATUS = (
    *("--no-optional-locks", "status", "--porcelain"),
    *("--untracked-files=no", "--ignore-submodules=all"),
)


class Submodule:
    """A submodule whose git dir its superproject keeps, as it sits before the moves.

    git_dir   its git dir, which the .git file of checkout names
    checkout  its checkout, which core.worktree names
    holder    the file of git_dir holding core.worktree
    worktree  core.worktree as written
    readable  whether git reads it
    borrowed  (entry, the store it names) of each line of its alternates file
    """

    def __init__(self, git_dir: Path, checkout: Path, holder: Path, worktree: str) -> None:
        self.git_dir, self.checkout = git_dir, checkout
        self.holder, self.worktree = holder, worktree
        self.readable = read_git(*SUBMODULE_STATUS, cwd=checkout) is not None
        alternates = git_dir / "objects" / "info" / "alternates"
        lines = alternates.read_text(encoding="utf-8").split("\n") if alternates.is_file() else []
        if any(line.startswith('"') for line in lines):
            raise Failure(f"cannot read a quoted path; write it without quotes in {alternates}")
        self.borrowed = [(line, (git_dir / "objects" / line).resolve()) for line in lines]

    def relink(self, moves: list[Move], journal: Journal) -> None:
        """Rewrites its links as moves, made, leave them, an absolute one staying absolute."""
        git_dir, checkout = moved_path(self.git_dir, moves), moved_path(self.checkout, moves)
        dotgit, holder = checkout / ".git", moved_path(self.holder, moves)
        objects = git_dir / "objects"
        alternates = objects / "info" / "alternates"
        for file in (dotgit, holder, alternates):
            if file.is_file():
                journal.step(
                    lambda file=file, content=file.read_bytes(): file.write_bytes(content),
                    f"{file} keeps a changed link of the submodule {self.checkout}",
                )
        if self.borrowed:
            lines = [
                line
                if (objects / line).resolve() == (store := moved_path(named, moves))
                else link_to(store, objects, line)
                for line, named in self.borrowed
            ]
            alternates.write_text("\n".join(lines), encoding="utf-8")
        if (git_dir, checkout) == (self.git_dir, self.checkout):
            return
        link = dotgit.read_text(encoding="utf-8")[len("gitdir:") :].strip()
        dotgit.write_text(f"gitdir: {link_to(git_dir, checkout, link)}\n", encoding="utf-8")
        value = link_to(checkout, git_dir, self.worktree)
        # In git_dir, git would follow the link this replaces.
        git("config", "--file", str(holder), "core.worktree", value, cwd="/")

    def check(self, moves: list[Move]) -> None:
        """Raises a Failure where git read it before moves and no longer does."""
        if self.readable:
            try:
                git(*SUBMODULE_STATUS, cwd=moved_path(self.checkout, moves))
            except (Failure, OSError) as error:
                raise Failure(
                    f"git cannot read the submodule {self.checkout} after the move "
                    f"({' '.join(str(error).split())}); move it out by hand, then convert"
                ) from None


def submodule_git_dirs(primary: Path) -> Generator[Path]:
    """The git dir of each submodule, nested ones included, that the repo of primary keeps
    for primary and its linked worktrees."""
    common = (primary / ".git").resolve()
    for holder in (common, *(common / "worktrees").glob("*")):
        yield from layout.submodule_repos(holder)


def submodule_at(git_dir: Path) -> Submodule | None:
    """None where its checkout is gone or names another git dir."""
    found = read_git(
        "--git-dir=.", "config", "-z", "--show-origin", "--get", "core.worktree", cwd=git_dir
    )
    if not found:
        return None
    origin, value = found.split("\0")[:2]
    checkout = (git_dir / value).resolve()
    if layout.gitdir_of(checkout) != git_dir:
        return None
    return Submodule(git_dir, checkout, git_dir / origin[len("file:") :], value)


def link_to(target: Path, start: Path, link: str) -> str:
    """target as link is written: absolute, or relative to start."""
    return str(target) if os.path.isabs(link) else os.path.relpath(target, start)


def submodule_refusals(primaries: Iterable[Move], moves: list[Move]) -> list[Refusal]:
    """The Refusal of each linked worktree of a submodule of primaries
    where moves move it or the submodule's git dir."""
    return [
        Refusal(
            f"{path} is a linked worktree of the submodule whose git dir is {git_dir}, "
            "and convert moves one of them",
            f"run `git -C {shlex.quote(str(path))} worktree remove {shlex.quote(str(path))}`; "
            "then convert",
            user=True,
        )
        for primary in primaries
        for git_dir in submodule_git_dirs(primary.source)
        for admin in sorted((git_dir / "worktrees").glob("*"))
        if (path := layout.recorded_path(admin)) is not None
        and path.exists()
        and (moved_path(git_dir, moves), moved_path(path, moves)) != (git_dir, path)
    ]


def worktree_links(primary: Path, worktrees: Iterable[Path]) -> dict[Path, bytes]:
    """The content of the .git file of each linked worktree and of each gitdir file of primary."""
    files = [path / ".git" for path in worktrees]
    files += (primary / ".git" / "worktrees").glob("*/gitdir")
    return {file: file.read_bytes() for file in files if file.is_file()}


def restore(primary: Path, worktrees: list[Path], links: dict[Path, bytes]) -> None:
    """Writes links back; where a file of them is gone, as a checkout stays moved,
    repairs the worktrees of primary instead."""
    if not all(file.is_file() for file in links):
        repair(primary, worktrees)
        return
    for file, content in links.items():
        if file.read_bytes() != content:
            file.write_bytes(content)


def misplaced(primary: Path, worktrees: Iterable[Worktree]) -> list[str]:
    listed = {found.path.resolve(): found for found in worktree_list(primary)}
    out = []
    for tree in worktrees:
        if tree.missing or not tree.shifts:
            continue
        found = listed.get(tree.target.resolve())
        if found is None or found.prunable:
            out.append(
                f"git lists the worktree {tree.target} {'as prunable' if found else 'elsewhere'}; run "
                f"`git -C {shlex.quote(str(primary))} worktree repair {shlex.quote(str(tree.target))}`"
            )
    return out


def remove_emptied(root: Path, worktrees: Iterable[Worktree], keep: Iterable[Path]) -> None:
    stops = {root, *root.parents, *keep}
    for tree in worktrees:
        folder = tree.source.parent
        while folder not in stops and folder.is_dir() and drop_folder(folder):
            print(f"epc: removed {folder}, which the moves emptied")
            folder = folder.parent


def moved_path(path: Path, moves: Iterable[Move]) -> Path:
    """Where path sits after moves, made in order."""
    for move in moves:
        if path == move.source or move.source in path.parents:
            path = move.target / path.relative_to(move.source)
    return path


# What the workspace root leaves unloaded of a repo's own agent setup, which stays in its checkout.
REPO_ONLY = ".claude/, .mcp.json, CLAUDE.md"


def stage_version(root: Path, version: str, commit: str | None) -> Path:
    """A temporary folder beside root holding the version folder of the pin (version, commit),
    which proves the pin runs before anything moves."""
    stage = None
    try:
        beside = next(folder for folder in root.parents if folder.is_dir())
        stage = Path(tempfile.mkdtemp(dir=beside, prefix=f".{root.name}.epicycle-"))
        launcher.version_folder(stage / version, version, commit)
    except BaseException as error:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if isinstance(error, OSError):
            raise Failure(
                f"cannot place the version folder of {version} beside {root}, and moved nothing: "
                f"{error}"
            ) from error
        raise
    return stage


def repo_of(workspace: layout.Workspace, top: Path) -> str | None:
    """The repo of workspace the checkout at top is another clone of;
    None for none, and for a checkout of the repo itself."""
    gitdir = layout.gitdir_of(top)
    common = layout.common_dir(gitdir) if gitdir else None
    url = read_git("remote", "get-url", "origin", cwd=top)
    found = None
    for repo, entry in workspace.repos.items():
        if common and common.resolve() == (layout.path(workspace, repo) / ".git").resolve():
            return None
        if url and url_key(url, top) == url_key(config.origin(entry), top):
            found = found or repo
    return found


def clone_refusal(workspace: layout.Workspace, top: Path, repo: str) -> Refusal:
    """The refusal of the checkout at top, another clone of repo of workspace."""
    return Refusal(
        f"{top} is another clone of {repo}",
        f"run `epc repo combine {shlex.quote(str(top))} --repo {repo}` in {workspace.root}",
        user=True,
    )


def joined(
    specs: list[Spec], directory: str | Path | None, cwd: Path
) -> tuple[Path | None, layout.Workspace | None, list[Move], list[Refusal]]:
    """(the workspace root or None where none is known, the workspace it holds or None,
    a Move per checkout, the Refusals found)
    of the checkouts of specs joining one workspace at directory.
    directory defaults to the folder each sits in."""
    refusals, found = [], {}  # found: checkout's root -> its Spec
    for item in specs:
        target = (cwd / item.value).resolve()
        top = layout.checkout_root(target) if target.exists() else None
        common = bare_repo(top, target) if target.exists() else None
        if common:
            refusals.append(bare_refusal(common, top))
        elif top is None:
            refusals.append(Refusal(f"{target} is no git checkout", "name a checkout's folder"))
        elif not is_primary(top):
            refusals.append(no_primary(top))
        else:
            found[top] = item
    if directory is None:
        parents = sorted({top.parent for top in found})
        if len(parents) > 1:
            refusals.append(
                Refusal(
                    f"the checkouts sit in {', '.join(map(str, parents))}",
                    "name the workspace's folder: --dir <dir>",
                    user=True,
                )
            )
        if len(parents) != 1:
            return None, None, [], refusals
        root = parents[0]
    else:
        root = (cwd / directory).resolve()
    unfit = folder_refusals(root)
    refusals += unfit
    held = layout.find_workspace(root)
    workspace = config.load_workspace(root) if held == root else None
    if held and held != root:
        refusals.append(
            Refusal(
                f"{root} sits in the workspace {held}",
                f"pass --dir {shlex.quote(str(held))} to join the workspace",
            )
        )
    elif held is None and layout.checkout_root(root):
        refusals.append(
            Refusal(
                f"{root} sits in the checkout {layout.checkout_root(root)}",
                f"pick a --dir outside {layout.checkout_root(root)}",
            )
        )
    elif root.exists() and not root.is_dir():
        refusals.append(
            Refusal(f"{root} exists and is no folder", "name another folder: --dir <dir>", True)
        )
    moves = []
    for top, item in found.items():
        try:
            name = item.name or repo_name(origin_of(top))
        except Failure as error:
            refusals.append(name_refusal(error))
            continue
        target = root / layout.PRIMARY / name
        listed = workspace is not None and name in workspace.repos
        if listed and top == layout.path(workspace, name).resolve():
            moves.append(Move(name, top, top))
            continue
        inside = layout.find_workspace(top)
        # Another workspace keeps what it holds: no step moves or combines it away.
        here = inside in (None, root)
        if workspace and here and (repo := repo_of(workspace, top)):
            refusals.append(clone_refusal(workspace, top, repo))
        elif listed and here:
            refusals.append(
                Refusal(
                    f"the workspace {root} holds {name}",
                    f"run `epc repo combine {shlex.quote(str(top))} --repo {name}` in {root} "
                    f"if it is a clone of {name}; else name the checkout: "
                    f"<name>={shlex.quote(str(top))}",
                    user=True,
                )
            )
        elif inside:
            refusals.append(
                Refusal(
                    f"{top} sits in the workspace {inside}",
                    f"name a checkout outside {inside}, such as a new clone",
                )
            )
        else:
            moves.append(Move(name, top, target))
    main = root / layout.PRIMARY
    plain = main.is_dir() and not (main / ".git").exists()
    if (
        not unfit
        and workspace is None
        and (main.exists() or main.is_symlink())
        and not plain
        and main not in {move.source for move in moves}
    ):
        fix = (
            f"move it aside, or run `epc convert <path>... {shlex.quote(str(main))}`"
            if (main / ".git").exists()
            else "move it aside, then convert"
        )
        refusals.append(
            Refusal(
                f"{main} exists, where the workspace holds its primary checkouts", fix, user=True
            )
        )
    return root, workspace, first_into_main(moves, main), refusals


class Plan:
    """What a convert does, built before anything changes.

    root       the workspace root; None where the checkouts name none
    workspace  the workspace already at root the checkouts join; None for a new one
    moves      a Move per primary checkout, a checkout the workspace already lists staying
    new        the moves of the checkouts the config lists anew
    linked     repo name -> a Worktree per linked worktree of its primary checkout
    strays     the Worktrees that move to their places in the layout
    unplaced   linked worktrees sit outside the layout, and the run moves none
    remotes    repo name -> its remotes, of each new checkout
    refusals   each Refusal standing
    bases      the suggested base of each feature a stray becomes
    peers      branch -> the repos whose peers the feature folder a stray fills takes
    updates    what the user updates by hand after the moves
    pinned     the local_pin of a new workspace
    relay      the folder is the workspace already
    """

    def __init__(
        self,
        root: Path | None,
        workspace: layout.Workspace | None,
        moves: list[Move],
        refusals: Iterable[Refusal],
        worktrees: bool = False,
        rerun: str = "epc convert --worktrees",
        relay: bool = False,
    ) -> None:
        self.root, self.workspace, self.moves, self.refusals = (
            root,
            workspace,
            moves,
            list(refusals),
        )
        self.relay = relay
        held = workspace.repos if workspace else {}
        self.new = [move for move in moves if move.name not in held]
        shared, twins = shared_refusals(self.new)
        self.refusals += shared + twins
        self.refusals += move_refusals(self.new)
        self.refusals += [
            reason for move in self.new for reason in placement_refusals(move, self.new)
        ]
        if (
            workspace is None
            and root
            and moves
            and all(move.source != root for move in moves)
            and (root / CONFIG).is_file()
            and layout.workspace_repos(root) is None
        ):
            self.refusals.append(
                Refusal(
                    f"{root / CONFIG} holds no repos",
                    "move it aside, then convert",
                    user=True,
                )
            )
        self.remotes = {}
        for move in self.new:
            try:
                self.remotes[move.name] = remotes_of(move.source)
            except Failure as error:
                self.refusals.append(failure_refusal(error))
        repos = {name: {"remotes": remotes} for name, remotes in self.remotes.items()}
        repos.update({name: entry for name, entry in held.items()})
        # Only the checkouts' names break this config, and the shared origins refused above.
        self.refusals += [
            Refusal(problem, NAMES_FIX, True)
            for problem in ([] if shared else config.workspace_problems({"repos": repos}))
        ]
        self.linked = self.place_worktrees(root) if root is not None else {}
        trees = [tree for listed in self.linked.values() for tree in listed]
        self.strays = inner_first(tree for tree in trees if tree.moves)
        standing = [
            found.folder
            for found in (layout.checkouts(workspace) if workspace else ())
            if found.folder is not None and found.repo not in self.linked
        ]
        self.refusals += worktree_refusals(root, trees, self.moves, standing)
        self.refusals += submodule_refusals(self.moves, [*self.moves, *self.strays])
        outside = [tree for tree in trees if tree.outside]
        self.unplaced = bool(outside) and not worktrees
        if self.unplaced:
            self.refusals.append(
                Refusal(
                    f"the linked worktrees {', '.join(str(tree.path) for tree in outside)} sit "
                    "outside the layout; --worktrees moves them as the plan shows",
                    f"review the plan, then run `{rerun}`",
                )
            )
        self.bases = base_lines(self.strays, trees)
        self.peers = self.folder_peers()
        self.pinned = None if workspace else local_pin([move.source for move in moves])
        self.updates = self.hand_updates()
        self.refusals = list({str(refusal): refusal for refusal in self.refusals}.values())

    def place_worktrees(self, root: Path) -> dict[str, list[Worktree]]:
        held = self.workspace.repos if self.workspace else {}
        names = set(held) | {move.name for move in self.moves}
        out = {}
        for move in self.moves:
            try:
                listed = worktree_list(move.source)
            except Failure as error:
                self.refusals.append(failure_refusal(error))
                continue
            stale = (
                {
                    recorded: place
                    for place, recorded in layout.moved_worktrees(self.workspace, move.name)
                }
                if self.workspace and move.name in held
                else {}
            )
            out[move.name] = place_worktrees(root, names, move, listed, stale)
        return out

    def folder_peers(self) -> dict[str, list[str]]:
        """Branch -> the repos whose peers the feature folder each stray fills takes:
        every repo of the workspace, or those the branch's epicyclePeers names,
        less those the folder holds."""
        names = list(
            dict.fromkeys(
                [*(self.workspace.repos if self.workspace else ()), *(m.name for m in self.moves)]
            )
        )
        out = {}
        for tree in self.strays:
            assert tree.branch is not None
            if tree.branch in out:
                continue
            key = f"branch.{tree.branch}.{worktree.PEERS_KEY}"
            choice = next(
                (
                    value
                    for value in (
                        read_git("config", "--get", key, cwd=move.source) for move in self.moves
                    )
                    if value is not None
                ),
                None,
            )
            wanted = (
                names
                if choice is None
                else []
                if choice == worktree.NO_PEERS
                else [name for name in choice.split(",") if name in names]
            )
            filled = {other.name for other in self.strays if other.branch == tree.branch}
            folder = tree.target.parent
            out[tree.branch] = [
                name
                for name in wanted
                if name not in filled
                and not ((folder / name).exists() or (folder / name).is_symlink())
            ]
        return {branch: repos for branch, repos in out.items() if repos}

    def hand_updates(self) -> list[str]:
        moving = [move for move in self.new if move.moves]
        out = []
        if moving or self.strays:
            out.append("update paths to the old checkouts in scripts, aliases and editor settings")
        several = (
            len({*(self.workspace.repos if self.workspace else ()), *(m.name for m in self.moves)})
            > 1
        )
        for move in self.moves:
            line = work_branch_line(
                move.source,
                move.target,
                move.name if several else None,
                sync.origin_default(move.source),
            )
            out += [line] if line else []
        for move in moving:
            for name, url, named in relative_remotes(move.source, self.remotes.get(move.name, {})):
                out.append(
                    f"the remote {name} of {move.name} names {url}, relative to {move.source}; run "
                    f"`git -C {shlex.quote(str(move.target))} remote set-url {name} "
                    f"{shlex.quote(str(named))}`"
                )
        if not moving:
            return out
        out.append(
            f"each repo's own agent settings ({REPO_ONLY}) load only in sessions opened in that repo; move "
            f"what the workspace needs to {self.root}"
        )
        return out

    def lines(self, refusals: bool = True) -> list[str]:
        out = [
            f"{self.root} is already the workspace; convert lays it out again"
            if self.relay
            else f"the checkouts join the workspace {self.root}"
            if self.workspace
            else f"{self.root} becomes the workspace"
            if self.root
            else "the workspace's folder is unknown"
        ]
        for move in self.moves:
            if not self.relay:
                out.append(
                    f"move {move.source} to {move.target}"
                    if move.moves
                    else f"keep {move.source} where it is"
                )
            out += [
                f"move the linked worktree {tree.path} to {tree.target}"
                for tree in self.linked.get(move.name, [])
                if tree.moves
            ]
        if self.remotes:
            assert self.root
            out.append(f"list {', '.join(self.remotes)} in {self.root / CONFIG}")
        if self.workspace is None:
            version = self.pinned[0] if self.pinned else "the newest release"
            out.append(f"pin the workspace at {version}")
        for branch, repos in self.peers.items():
            assert self.root
            folder = layout.folder(layout.Workspace(self.root, {}), branch)
            out += [
                f"add a peer of {repo} at {folder / repo}, at its origin's default branch"
                for repo in repos
            ]
        out += [f"by hand: {line}" for line in self.bases + self.updates]
        return out + ([f"refused: {refusal}" for refusal in self.refusals] if refusals else [])

    def move(self, root: Path, version: str | None, commit: str | None) -> None:
        """Places the version folder of the pin (version, commit) of a new workspace at root,
        and moves the checkouts and the worktrees, as place does;
        a signal while place holds rolls back,
        and one after raises KeyboardInterrupt as the moves end."""
        with interrupting():
            stage = (
                stage_version(root, version, commit) if self.workspace is None and version else None
            )
            try:
                leaving = [(move.source, move.target) for move in self.new if move.moves]
                leaving += [(tree.path, tree.target) for tree in self.strays if tree.path.exists()]
                for source, target in leaving:
                    for pid, command in holders(source):
                        print(
                            f"epc: warning: process {pid} ({command}) works in {source}; it follows the checkout "
                            f"to {target}",
                            file=sys.stderr,
                        )
                place(self.moves, self.strays, self.linked)
                self.placed = True
                if stage is not None and version:
                    placed = root / layout.VERSIONS / version
                    if not placed.exists():
                        placed.parent.mkdir(exist_ok=True)
                        os.rename(stage / version, placed)
            finally:
                if stage is not None:
                    shutil.rmtree(stage, ignore_errors=True)

    @contextlib.contextmanager
    def listing(self, root: Path) -> Generator[None]:
        """Holds the workspace from before a checkout moves until the config lists it,
        and refuses first where the config cannot."""
        if self.workspace is not None and not self.remotes:
            yield
            return
        alone = harness.alone_where_possible if self.workspace is None else harness.alone
        with alone(root):
            if self.workspace is not None:
                merged_config(root, self.remotes)
            elif layout.workspace_repos(root) is not None:
                raise Failure(f"another command made the workspace {root}; run `epc convert` again")
            yield

    def run(self) -> int:
        root = self.root
        assert root
        version, commit = (
            resolved_pin(self.pinned, None) if self.workspace is None else (None, None)
        )
        self.placed = False
        with self.listing(root):
            try:
                self.move(root, version, commit)
            except KeyboardInterrupt:
                if not self.placed:
                    raise Failure("interrupted; moved none") from None
                moved = ", ".join(str(tree.target) for tree in self.strays)
                by_hand = (
                    f"; run the setup of each worktree it moved by hand: {moved}" if moved else ""
                )
                raise Failure(
                    f"interrupted after the moves; the config, the setups and the peers stay undone: run "
                    f"`epc convert {shlex.quote(str(root))}`, then `epc sync`, which fills the peers{by_hand}"
                ) from None
            remove_emptied(root, self.strays, [move.target for move in self.moves])
            if self.workspace is None:
                if write_config(root, self.remotes, version, commit):
                    print(f"epc: wrote {root / CONFIG}")
            elif self.remotes:
                add_to_config(root, self.remotes)
                print(f"epc: added {', '.join(self.remotes)} to {root / CONFIG}")
        problems = []
        try:
            finish(root, None)
        except (Failure, config.ConfigError, layout.LayoutError) as error:
            problems.append(str(error))
        workspace = config.load_workspace(root)
        for tree in self.strays:
            try:
                setup(workspace, tree.name, tree.target)
            except Failure as error:
                problems.append(str(error))
        for branch, repos in self.peers.items():
            try:
                plans = worktree.feature_peers(workspace, branch, repos)
                for plan in plans:
                    worktree.check_gone(workspace, plan.repo, plan.target)
                problems += worktree.add_all(workspace, plans)
            except Failure as error:
                problems.append(str(error))
        if self.workspace is not None:
            for name in self.remotes:
                worktree.add_peers(root, name)
        if problems:
            raise Failure("; ".join(problems))
        return 0


def foreign_checkouts(workspace: layout.Workspace, target: Path) -> list[Refusal]:
    root = workspace.root
    if target == root:
        return []
    top = layout.checkout_root(target, top=root)
    tops = [top] if top else [sub for sub in layout.subfolders(target) if (sub / ".git").exists()]
    out = []
    for found in tops:
        if layout.place(workspace, found).kind is not None:
            continue
        repo = repo_of(workspace, found)
        if repo:
            out.append(clone_refusal(workspace, found, repo))
            continue
        out.append(
            Refusal(
                f"{found} sits in the workspace {root} and is no checkout of the workspace",
                "move it out of the workspace, then run "
                f"`epc convert <its new path> --dir {shlex.quote(str(root))}`",
                user=True,
            )
        )
    return out


def relay(held: Path, target: Path, worktrees: bool, rerun: str) -> Plan:
    workspace = config.load_workspace(held)
    primaries = [(repo, layout.path(workspace, repo)) for repo in workspace.repos]
    moves = [Move(repo, primary, primary) for repo, primary in primaries if is_primary(primary)]
    return Plan(
        held,
        workspace,
        moves,
        foreign_checkouts(workspace, target),
        worktrees=worktrees,
        rerun=rerun,
        relay=True,
    )


def convert(
    paths: Sequence[str] = (),
    directory: str | None = None,
    dry_run: bool = False,
    worktrees: bool = False,
) -> int:
    """Converts the checkouts of the [<name>=]<path> arguments paths, default the current directory.
    One path without directory becomes a workspace in place; several, or a directory, join one.
    Without worktrees, a linked worktree outside the layout refuses.
    dry_run prints the plan and changes nothing, exiting 1 where a refusal stands."""
    cwd = Path.cwd()
    specs = [spec(path, url=False) for path in paths] or [Spec(".", None, ".")]
    rerun = shlex.join(
        ["epc", "convert", *paths, *(["--dir", directory] if directory else []), "--worktrees"]
    )
    if len(specs) == 1 and directory is None:
        target = (cwd / specs[0].value).resolve()
        if not target.is_dir():
            raise Failure(f"{target} is no git checkout; name a checkout's folder")
        held = layout.find_workspace(target)
        if held:
            plan = relay(held, target, worktrees, rerun)
        else:
            root, moves, refusals = in_place(target, specs[0].name)
            plan = Plan(root, None, moves, refusals, worktrees=worktrees, rerun=rerun)
    else:
        plan = Plan(*joined(specs, directory, cwd), worktrees=worktrees, rerun=rerun)
    if dry_run:
        for line in plan.lines():
            print(f"epc: {line}")
        if plan.refusals:
            raise Failure(
                f"the dry run changed nothing; {len(plan.refusals)} refused, each named above with its fix"
            )
        print("epc: a dry run: changed nothing")
        return 0
    if plan.refusals:
        if plan.unplaced:
            for line in plan.lines(refusals=False):
                print(f"epc: {line}")
        raise Failure("\n".join(map(str, plan.refusals)))
    for line in plan.lines():
        print(f"epc: {line}")
    sys.stdout.flush()
    return plan.run()
