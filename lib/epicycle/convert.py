"""`epc convert`: builds a workspace around checkouts in place, or joins checkouts to one."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Sequence
from pathlib import Path

from . import config
from . import feature
from . import harness
from . import layout
from . import provider
from . import sync
from . import worktree
from .git import Failure
from .git import git
from .git import is_bare
from .git import read_git
from .workspace import CONFIG
from .workspace import Spec
from .workspace import add_to_config
from .workspace import finish
from .workspace import is_relative_path
from .workspace import merged_config
from .workspace import repo_name
from .workspace import same_path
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
    """A reason the conversion cannot run, with its fix."""

    def __init__(self, reason: str, fix: str) -> None:
        self.reason, self.fix = reason, fix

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
        return Refusal(error.reason, error.fix)
    return Refusal(str(error), "fix what git names, then convert")


def name_refusal(error: Failure) -> Refusal:
    """The refusal of a checkout whose origin gives no repo name."""
    if isinstance(error, NoOrigin):
        return failure_refusal(error)
    return Refusal(str(error), NAMES_FIX)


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
        f"run `epc repo add {origin}`; "
        "add each other checkout with `epc convert <path> --dir <that workspace>`, "
        "then run `epc setup` in that workspace, and for a branch of it there "
        f"`git -C main/<the name that prints> fetch {quoted} <branch>:<type>/<slug>`, "
        "a branch name that the repo does not have"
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
    return Refusal(reason, fresh_fix(common, project))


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
                f"run `epc convert --dry-run {shlex.quote(str(held))}`",
            )
        return Refusal(
            f"{top} is a linked worktree", f"run `epc convert {shlex.quote(str(common.parent))}`"
        )
    return Refusal(
        f"{top} is no primary checkout, which convert cannot move: its .git is a file",
        fresh_fix(top, top.parent),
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
        return [Refusal(named, f"name a folder outside {held}: --dir <dir>")]
    main = root / layout.PRIMARY
    if main.is_symlink() and not is_primary(main):
        away = f"move {main} out of {root}, then convert"
        return [Refusal(f"{main} is a symlink to no primary checkout", away)]
    refused = held_bare(main, root)
    if refused is None and (main / ".git").is_file():
        refused = Refusal(
            f"{main} is no primary checkout: its .git is a file",
            move_worktree(root, main) or fresh_fix(main, root),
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

    path    where git records it, its symlinks resolved
    branch  its branch; None where detached
    lock    its lock reason, "" for a lock without one; None where unlocked
    """

    def __init__(self, path: Path) -> None:
        self.path, self.branch, self.lock = path.resolve(), None, None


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
    return [found for found in out if found.path != Path(checkout).resolve()]


# Files in a worktree's git dir while an operation is under way.
OPERATIONS = {
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase",
    "MERGE_HEAD": "a merge",
    "BISECT_LOG": "a bisect",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
}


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
            "each repo, and for a branch of another clone, then there "
            "`git -C main/<its repo's name> fetch <each other clone> <branch>:<type>/<slug>`, "
            "a branch name that the repo does not have",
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
        Refusal(f"{' and '.join(found)} each go to {target}", NAMES_FIX)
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
        return Refusal(f"{parked} exists", "move it aside, then convert")
    return None


def filesystem_refusal(path: Path, move: Move) -> Refusal | None:
    existing = next(folder for folder in move.target.parents if folder.exists())
    if move.moves and path.stat().st_dev != existing.stat().st_dev:
        return Refusal(
            f"{path} sits on another filesystem than {move.target}",
            f"move it to {existing}'s filesystem, or pick a --dir on its own, then convert",
        )
    return None


def minimum_refusal(checkout: Path) -> Refusal | None:
    """The Refusal of checkout where its epicycle.json needs a newer epc."""
    refused = config.checkout_too_new(checkout)
    return Refusal(refused, "then convert") if refused else None


def placement_refusals(move: Move, moves: list[Move]) -> list[Refusal]:
    """Each Refusal of the primary checkout of move taking its place: its target taken
    outside the source of each of moves, which empties as it moves,
    or its own epicycle.json refused."""
    out = []
    if move.moves and taken(move.target, moves):
        out.append(Refusal(f"{move.target} exists", "move it aside, then convert"))
    if (move.source / CONFIG).is_file():
        newer = minimum_refusal(move.source)
        if newer:
            return out + [newer]
        try:
            config.load(move.source)
        except config.ConfigError as error:
            out.append(Refusal(str(error), f"edit {move.source / CONFIG}, then convert"))
    return out


def taken(target: Path, moves: Iterable[Move]) -> bool:
    """Whether something sits at target that stays there;
    the source of a move among moves holding target empties as it moves."""
    held = target.exists() or target.is_symlink()
    return held and not any(move.moves and move.source in target.parents for move in moves)


class Linked:
    """A linked worktree of a repo of the conversion, which stays where it is
    or goes along with a folder that moves.

    name     the repo's name in the workspace config
    branch   its branch; None where detached
    source   where it sits once the checkouts have moved
    admin    the git dir its .git file names, before the moves;
             None where the worktree is gone or names none that exists
    outside  sits outside the layout
    """

    def __init__(
        self, name: str, branch: str | None, source: Path, admin: Path | None, outside: bool
    ) -> None:
        self.name, self.branch, self.source = name, branch, source
        self.admin, self.outside = admin, outside


def at_place(root: Path, names: Iterable[str], name: str, path: Path, branch: str | None) -> bool:
    """Whether path is a place of the repo name: outside .tasks, a worktree holding a branch
    is at its place in that branch's folder alone."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    laid, folder, task = layout.laid_out(layout.Workspace(root, dict.fromkeys(names)), parts)
    return laid == name and (task is not None or branch is None or folder == branch)


def linked_worktrees(
    root: Path,
    names: set[str],
    move: Move,
    moves: list[Move],
    listed: list[Listed],
    stale: dict[Path, Path],
) -> list[Linked]:
    """A Linked per Listed of listed, the linked worktrees of the repo of move,
    in the workspace at root holding the repos names once moves are made.
    Leaves out one whose .git file names another repo, as beside a copy of its clone:
    git lists it here, and it belongs to that repo.
    A peer is inside the layout wherever it sits.
    stale: path git records -> the place of the layout holding that worktree."""
    out = []
    admins = (move.source / ".git" / "worktrees").resolve()
    for found in listed:
        place = stale.get(found.path)
        named = layout.gitdir_of(place or found.path)
        admin = None
        if named and same_path(named.parent, admins):
            admin = admins / named.name
        elif named and named.exists():
            continue
        elif named and place:
            # As after a rename of the workspace: a place of the layout is this repo's.
            admin = admins / named.name
        if admin and not admin.exists():
            admin = None
        source = place or moved_path(found.path, moves)
        outside = found.lock != layout.PEER_LOCK and not at_place(
            root, names, move.name, source, found.branch
        )
        out.append(Linked(move.name, found.branch, source, admin, outside))
    return out


def why_it_stays(
    root: Path,
    tree: Linked,
    trees: list[Linked],
    moves: list[Move],
    default: str | None,
    hosted: Collection[str],
) -> str | None:
    """Why the plan prints no commands that make the worktree tree, outside the layout, a feature;
    None where it does. What git refuses itself, such as a locked worktree, is no reason.
    trees: every linked worktree of the conversion's repos.
    default: the default branch of tree's origin.
    hosted: the repos whose origin a provider serves, where a feature takes an issue."""
    if tree.admin is None:
        primary = next(move.target for move in moves if move.name == tree.name)
        return (
            f"its folder is gone or names no git dir; to link it to {tree.name} once the folder "
            f"is back, run `git -C {shlex.quote(str(primary))} worktree repair "
            f"{shlex.quote(str(tree.source))}`"
        )
    if tree.branch is None:
        return "it is detached"
    if tree.branch == default:
        return f"it holds the default branch {tree.branch}"
    if worktree.item_of(tree.branch):
        return f"its branch {tree.branch} reads as an issue"
    try:
        layout.folder(layout.Workspace(root, {}), tree.branch)
        if tree.name in hosted:
            feature.check_feature_name(tree.branch)
    except (Failure, layout.LayoutError) as error:
        return str(error)
    inner = next((t for t in trees if t.admin and tree.source in t.source.parents), None)
    if inner:
        return f"it holds the worktree {inner.source}"
    target = root / tree.branch / tree.name
    return f"{target} is taken" if taken(target, moves) else None


def worktree_lines(
    root: Path,
    trees: list[Linked],
    moves: list[Move],
    defaults: dict[str, str | None],
    several: bool,
    hosted: Collection[str],
) -> list[str]:
    """A line per linked worktree outside the layout: that it stays where it is,
    or the commands that bring it in as a feature, which run from any folder.
    The worktrees of one branch in several repos share one line,
    as `epc feature start` puts a peer where a later move would go.
    moves: the primary checkouts'.
    defaults: repo name -> its origin's default branch.
    several: the workspace holds several repos, so the command names them.
    hosted: the repos whose origin a provider serves, which alone take --title."""
    primaries = {move.name: move.target for move in moves}
    out, brought = [], {}  # brought: branch -> repo name -> its worktree
    for tree in trees:
        if not tree.outside:
            continue
        why = why_it_stays(root, tree, trees, moves, defaults[tree.name], hosted)
        twin = brought.get(tree.branch, {}).get(tree.name)
        if why is None and twin:
            why = f"{twin.source} takes its place"
        if why:
            out.append(f"the worktree {tree.source} stays where it is: {why}")
        else:
            brought.setdefault(tree.branch, {})[tree.name] = tree
    for branch, group in brought.items():
        folder = root / branch
        commands = [
            command
            for name, tree in group.items()
            for command in worktree.move_commands(primaries[name], tree.source, folder / name)
        ]
        starts = []
        for titled in (True, False):
            names = [name for name in group if (name in hosted) == titled]
            if names:
                repos = f" --repo {','.join(names)}" if several else ""
                title = " --title <title>" if titled else ""
                starts.append(
                    f"cd {shlex.quote(str(root))} && "
                    f"epc feature start {shlex.quote(branch)}{repos}{title}"
                )
        steps = ", ".join(f"`{command}`" for command in dict.fromkeys(commands))
        then = ", then ".join(f"`{command}`" for command in starts)
        named = " and ".join(str(tree.source) for tree in group.values())
        out.append(f"to bring in {named}, run {steps}, then {then}")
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


def place(moves: list[Move], linked: dict[str, list[Linked]]) -> None:
    """Moves the primary checkouts of moves, rewrites the links of their linked worktrees
    and submodules, and checks that git reads each submodule.
    linked: repo name -> its linked worktrees.
    One Journal holds it all: any failure or interrupt undoes every step;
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
                move_one(move, journal)
            for trees in linked.values():
                for tree in trees:
                    relink(tree, moves, journal)
            for submodule in submodules:
                submodule.relink(moves, journal)
            for submodule in submodules:
                submodule.check(moves)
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


def write_back(file: Path, content: bytes) -> None:
    """Leaves a file that holds content alone, as one whose change failed for want of permission."""
    if file.read_bytes() != content:
        file.write_bytes(content)


def relink(tree: Linked, moves: list[Move], journal: Journal) -> None:
    """Rewrites the two links between tree and its git dir as moves, made, leave them.
    `git worktree repair` would take over each worktree the repo lists that is another repo's."""
    if tree.admin is None:
        return
    admin, dotgit = moved_path(tree.admin, moves), tree.source / ".git"
    for file, prefix, target in ((dotgit, "gitdir: ", admin), (admin / "gitdir", "", dotgit)):
        content = file.read_bytes()
        link = os.fsdecode(content).removeprefix("gitdir:").strip()
        if (file.parent / link).resolve() == target.resolve():
            continue
        journal.step(
            lambda file=file, content=content: write_back(file, content),
            f"{file} keeps a changed link of the worktree {tree.source}",
        )
        file.write_bytes(os.fsencode(f"{prefix}{link_to(target, file.parent, link)}\n"))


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
                    lambda file=file, content=file.read_bytes(): write_back(file, content),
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
        )
        for primary in primaries
        for git_dir in submodule_git_dirs(primary.source)
        for admin in sorted((git_dir / "worktrees").glob("*"))
        if (path := layout.recorded_path(admin)) is not None
        and path.exists()
        and (moved_path(git_dir, moves), moved_path(path, moves)) != (git_dir, path)
    ]


def moved_path(path: Path, moves: Iterable[Move]) -> Path:
    """Where path sits after moves, made in order."""
    for move in moves:
        if path == move.source or move.source in path.parents:
            path = move.target / path.relative_to(move.source)
    return path


# What the workspace root leaves unloaded of a repo's own agent setup, which stays in its checkout.
REPO_ONLY = ".mcp.json, a CLAUDE.md beside an AGENTS.md, and .claude/ but its skills and agents"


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
    primary = shlex.quote(str(layout.path(workspace, repo)))
    return Refusal(
        f"{top} is another clone of {repo}",
        "leave it out; for a branch of it, run "
        f"`git -C {primary} fetch {shlex.quote(str(top))} <branch>:<type>/<slug>`, "
        "a branch name that the repo does not have",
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
            Refusal(f"{root} exists and is no folder", "name another folder: --dir <dir>")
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
        # Another workspace keeps what it holds: no step moves it away.
        here = inside in (None, root)
        if workspace and here and (repo := repo_of(workspace, top)):
            refusals.append(clone_refusal(workspace, top, repo))
        elif listed and here:
            refusals.append(
                Refusal(
                    f"the workspace {root} holds {name}",
                    f"name the checkout: <name>={shlex.quote(str(top))}",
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
            Refusal(f"{main} exists, where the workspace holds its primary checkouts", fix)
        )
    return root, workspace, first_into_main(moves, main), refusals


class Plan:
    """What a convert does, built before anything changes.

    root       the workspace root; None where the checkouts name none
    workspace  the workspace already at root the checkouts join; None for a new one
    moves      a Move per primary checkout, a checkout the workspace already lists staying
    new        the moves of the checkouts the config lists anew
    defaults   repo name -> its origin's default branch, of each of moves
    linked     repo name -> a Linked per linked worktree of its primary checkout
    worktrees  the line on each linked worktree outside the layout
    remotes    repo name -> its remotes, of each new checkout
    refusals   each Refusal standing
    updates    what the user updates by hand after the moves
    relay      the folder is the workspace already
    """

    def __init__(
        self,
        root: Path | None,
        workspace: layout.Workspace | None,
        moves: list[Move],
        refusals: Iterable[Refusal],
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
        if workspace:
            primaries = [layout.path(workspace, repo) for repo in held]
            self.refusals += filter(None, map(minimum_refusal, primaries))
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
            Refusal(problem, NAMES_FIX)
            for problem in ([] if shared else config.workspace_problems({"repos": repos}))
        ]
        self.defaults = {move.name: sync.origin_default(move.source) for move in moves}
        self.linked = self.list_worktrees(root) if root is not None else {}
        self.worktrees = self.lines_on_worktrees(root) if root is not None else []
        self.refusals += submodule_refusals(self.moves, self.moves)
        self.updates = self.hand_updates()
        self.refusals = list({str(refusal): refusal for refusal in self.refusals}.values())

    def repo_names(self) -> set[str]:
        """The repos of the workspace once the checkouts have joined it."""
        held = self.workspace.repos if self.workspace else {}
        return set(held) | {move.name for move in self.moves}

    def list_worktrees(self, root: Path) -> dict[str, list[Linked]]:
        held = self.workspace.repos if self.workspace else {}
        out = {}
        for move in self.moves:
            try:
                listed = worktree_list(move.source)
            except Failure as error:
                self.refusals.append(failure_refusal(error))
                continue
            stale = (
                {
                    recorded.resolve(): place
                    for place, recorded in layout.moved_worktrees(self.workspace, move.name)
                }
                if self.workspace and move.name in held
                else {}
            )
            out[move.name] = linked_worktrees(
                root, self.repo_names(), move, self.moves, listed, stale
            )
        return out

    def lines_on_worktrees(self, root: Path) -> list[str]:
        trees = [tree for listed in self.linked.values() for tree in listed]
        several = len(self.repo_names()) > 1
        held = self.workspace.repos if self.workspace else {}
        entries = {name: {"remotes": remotes} for name, remotes in self.remotes.items()} | held
        hosted = {
            name
            for name, entry in entries.items()
            if provider.provider(config.origin(entry))[0] is not None
        }
        return worktree_lines(root, trees, self.moves, self.defaults, several, hosted)

    def hand_updates(self) -> list[str]:
        moving = [move for move in self.new if move.moves]
        out = []
        if moving:
            out.append("update paths to the old checkouts in scripts, aliases and editor settings")
        several = len(self.repo_names()) > 1
        for move in self.moves:
            line = work_branch_line(
                move.source,
                move.target,
                move.name if several else None,
                self.defaults[move.name],
            )
            out += [line] if line else []
        for move in self.new:
            for record, folder, owner in sync.shared_records(move.source):
                out.append(
                    f"{move.target} records the worktree {folder}, which belongs to {owner}; "
                    "`epc sync` refuses until you delete the stale record "
                    f"{moved_path(record, self.moves)}"
                )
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

    def lines(self) -> list[str]:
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
        if self.remotes:
            assert self.root
            out.append(f"list {', '.join(self.remotes)} in {self.root / CONFIG}")
        out += [f"by hand: {line}" for line in self.worktrees + self.updates]
        return out + [f"refused: {refusal}" for refusal in self.refusals]

    def move(self) -> None:
        """Moves the checkouts, as place does;
        a signal while place holds rolls back,
        and one after raises KeyboardInterrupt as the moves end."""
        with interrupting():
            place(self.moves, self.linked)
            self.placed = True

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
        self.placed = False
        with self.listing(root):
            try:
                self.move()
            except KeyboardInterrupt:
                if not self.placed:
                    raise Failure("interrupted; moved none") from None
                raise Failure(
                    f"interrupted after the moves; the config, the setups and the peers stay undone: run "
                    f"`epc convert {shlex.quote(str(root))}`, then `epc sync`, which fills the peers"
                ) from None
            if self.workspace is None:
                if write_config(root, self.remotes):
                    print(f"epc: wrote {root / CONFIG}")
            elif self.remotes:
                add_to_config(root, self.remotes)
                print(f"epc: added {', '.join(self.remotes)} to {root / CONFIG}")
        problems = []
        try:
            finish(root)
        except (Failure, config.ConfigError, layout.LayoutError) as error:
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
            )
        )
    return out


def relay(held: Path, target: Path) -> Plan:
    workspace = config.load_workspace(held)
    primaries = [(repo, layout.path(workspace, repo)) for repo in workspace.repos]
    moves = [Move(repo, primary, primary) for repo, primary in primaries if is_primary(primary)]
    return Plan(held, workspace, moves, foreign_checkouts(workspace, target), relay=True)


def convert(paths: Sequence[str] = (), directory: str | None = None, dry_run: bool = False) -> int:
    """Converts the checkouts of the [<name>=]<path> arguments paths, default the current directory.
    One path without directory becomes a workspace in place; several, or a directory, join one.
    A linked worktree outside the layout stays where it is.
    dry_run prints the plan and changes nothing, exiting 1 where a refusal stands."""
    cwd = Path.cwd()
    specs = [spec(path, url=False) for path in paths] or [Spec(".", None, ".")]
    if len(specs) == 1 and directory is None:
        target = (cwd / specs[0].value).resolve()
        if not target.is_dir():
            raise Failure(f"{target} is no git checkout; name a checkout's folder")
        held = layout.find_workspace(target)
        if held:
            plan = relay(held, target)
        else:
            root, moves, refusals = in_place(target, specs[0].name)
            plan = Plan(root, None, moves, refusals)
    else:
        plan = Plan(*joined(specs, directory, cwd))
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
        raise Failure("\n".join(map(str, plan.refusals)))
    for line in plan.lines():
        print(f"epc: {line}")
    sys.stdout.flush()
    return plan.run()
