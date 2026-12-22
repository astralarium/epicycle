"""Paths of a workspace's checkouts, and a directory's place among them."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import environment

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator
    from typing import Any

CONFIG = "epicycle.json"
MAIN = "main"
PRIMARY = "main"
TASKS = ".tasks"
# A repo name: letters, digits, `.`, `_` and `-`, not opening with `.` or `-`.
REPO_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
TASK = re.compile(rf"(?P<repo>{REPO_PATTERN})#(?P<number>[0-9]+\.[0-9]+)")
TASK_FORM = "<repo>#<n>.<k>"
VERSIONS = ".epicycle"
# The lock reason of a peer: `git worktree add --detach --lock --reason "epicycle peer"`.
PEER_LOCK = "epicycle peer"


def cache_folder() -> Path:
    base = environment.XDG_CACHE_HOME.read() or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(os.path.realpath(environment.CACHE.read() or os.path.join(base, "epicycle")))


class LayoutError(Exception):
    """A layout refusal; the message says why."""


def branch_folder(branch: str) -> str:
    folder = branch.replace("/", "-")
    if folder in ("", ".", "..", PRIMARY):
        raise LayoutError(f"branch {branch!r} takes the folder {folder!r}, which the layout keeps")
    return folder


def branch_of_folder(branches: Iterable[str], folder: str) -> str | None:
    """The branch whose branch folder is folder; None for no branch or several."""
    found = []
    for branch in branches:
        try:
            if branch_folder(branch) == folder:
                found.append(branch)
        except LayoutError:
            pass
    return found[0] if len(found) == 1 else None


def task_folder(task: str) -> str:
    return task.replace("#", "-")


def task_issue(task: str) -> int:
    match = TASK.fullmatch(task)
    assert match is not None
    return int(match["number"].partition(".")[0])


def folder_task(folder: str) -> str | None:
    """None for a name outside the form."""
    repo, dash, number = folder.rpartition("-")
    task = f"{repo}#{number}"
    return task if dash and TASK.fullmatch(task) else None


class Workspace:
    """A workspace's root and the epicycle.json fields the layout and the launcher read.

    root     the workspace folder
    repos    repo name -> its entry
    version  the pin's version, as written; None where unpinned
    commit   the pin's commit, as written; None where unpinned
    """

    def __init__(
        self,
        root: str | Path,
        repos: dict[str, Any],
        version: str | None = None,
        commit: str | None = None,
    ) -> None:
        self.root, self.repos, self.version, self.commit = Path(root), repos, version, commit


def read_config(folder: str | Path) -> dict[str, Any] | None:
    """None where folder holds none."""
    path = Path(folder) / CONFIG
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise LayoutError(f"{path} is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise LayoutError(f"{path} must be a JSON object")
    return data


def workspace_repos(folder: str | Path) -> dict[str, Any] | None:
    """None where folder holds no repos.
    Refuses a config that fails to parse or whose repos is not an object."""
    data = read_config(folder)
    if data is None or "repos" not in data:
        return None
    if not isinstance(data["repos"], dict):
        raise LayoutError(
            f"{Path(folder) / CONFIG}: repos must be an object, repo name to its entry"
        )
    return data["repos"]


def read_workspace(root: str | Path) -> Workspace:
    """config.load_workspace reads the other fields."""
    repos = workspace_repos(root)
    if repos is None:
        raise LayoutError(f"{Path(root) / CONFIG} holds no repos")
    data = read_config(root)
    assert data is not None
    return Workspace(root, dict(repos), data.get("version"), data.get("commit"))


def path(
    workspace: Workspace, repo: str, branch: str | None = None, task: str | None = None
) -> Path:
    if repo not in workspace.repos:
        raise LayoutError(f"the workspace holds no repo {repo!r}")
    if branch is None:
        if task is not None:
            raise LayoutError(f"task {task!r} needs its feature branch")
        folder = workspace.root / PRIMARY
    elif task is None:
        folder = workspace.root / branch_folder(branch)
    else:
        if task in ("", ".", "..") or "/" in task:
            raise LayoutError(f"task {task!r} names no folder")
        folder = workspace.root / TASKS / branch_folder(branch) / task_folder(task)
    return folder / repo


class Place:
    """A directory's place in its workspace.
    Each field is None where the place has none.

    workspace  the Workspace holding the directory
    root       the checkout's root folder
    repo       the checkout's repo
    folder     the branch folder: main for a primary
    task       the task folder's name, for a task worktree and the peers beside it
    kind       primary, feature, task or peer
    """

    def __init__(
        self,
        workspace: Workspace,
        root: Path | None = None,
        repo: str | None = None,
        folder: str | None = None,
        task: str | None = None,
        kind: str | None = None,
    ) -> None:
        self.workspace, self.root, self.repo = workspace, root, repo
        self.folder, self.task, self.kind = folder, task, kind


def is_workspace(folder: Path) -> bool:
    """A folder inside a checkout, as a fixture sits,
    must also hold a listed repo's primary checkout."""
    if (folder / ".git").exists():
        return False
    repos = workspace_repos(folder)
    if repos is None:
        return False
    return checkout_root(folder) is None or any(
        (folder / PRIMARY / repo / ".git").exists() for repo in repos
    )


def find_workspace(directory: str | Path) -> Path | None:
    start = Path(directory).resolve()
    return next((folder for folder in (start, *start.parents) if is_workspace(folder)), None)


def gitdir_of(root: Path) -> Path | None:
    """Resolves a relative path in the .git file against root;
    None where the file names no gitdir."""
    dotgit = root / ".git"
    if dotgit.is_dir():
        return dotgit
    try:
        text = dotgit.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    if not text.startswith("gitdir:"):
        return None
    return (root / text[len("gitdir:") :].strip()).resolve()


def common_dir(gitdir: Path) -> Path:
    try:
        text = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return gitdir.resolve()
    return (gitdir / text).resolve()


def locked_as_peer(gitdir: Path) -> bool:
    try:
        return (gitdir / "locked").read_text(encoding="utf-8").strip() == PEER_LOCK
    except (OSError, ValueError):
        return False


def checkout_root(directory: str | Path, top: str | Path | None = None) -> Path | None:
    """The walk stops at top, where given,
    and at each folder of GIT_CEILING_DIRECTORIES above directory.
    None outside a checkout."""
    start = Path(directory).resolve()
    ceilings = {
        Path(folder).resolve()
        for folder in environment.GIT_CEILING_DIRECTORIES.read().split(os.pathsep)
        if folder
    }
    for folder in (start, *start.parents):
        if folder == top or (folder != start and folder in ceilings):
            return None
        if (folder / ".git").exists():
            return folder
    return None


def is_linked(gitdir: Path) -> bool:
    """A submodule or a separate git dir has no commondir."""
    return (gitdir / "commondir").is_file()


def linked_worktrees(primary: str | Path) -> list[Path]:
    """Reads files: each admin dir's gitdir file names the worktree's .git file."""
    out = []
    for admin in sorted((Path(primary) / ".git" / "worktrees").glob("*")):
        try:
            dotgit = Path((admin / "gitdir").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        out.append((admin / dotgit).parent if not dotgit.is_absolute() else dotgit.parent)
    return out


def locate(directory: str | Path) -> Place | None:
    root = find_workspace(directory)
    return None if root is None else place(read_workspace(root), directory)


def laid_out(
    workspace: Workspace, parts: tuple[str, ...]
) -> tuple[str, str, str | None] | tuple[None, None, None]:
    """(repo, branch folder, task) of the checkout at parts, its path under the workspace root,
    where parts match the layout; (None, None, None) elsewhere."""
    nowhere = (None, None, None)
    if parts[:1] == (TASKS,):
        if len(parts) < 3:
            return nowhere
        folder, task, rest = parts[1], parts[2], parts[3:]
    elif parts and not parts[0].startswith("."):
        folder, task, rest = parts[0], None, parts[1:]
    else:
        return nowhere
    return (rest[0], folder, task) if len(rest) == 1 and rest[0] in workspace.repos else nowhere


def repo_of(workspace: Workspace, gitdir: Path) -> str | None:
    """None where no repo matches."""
    common = common_dir(gitdir)
    return next(
        (repo for repo in workspace.repos if (path(workspace, repo) / ".git").resolve() == common),
        None,
    )


def kind(
    workspace: Workspace, checkout: Path, in_tasks: bool
) -> tuple[str, str] | tuple[None, None]:
    """(kind, repo): a linked worktree of a listed repo is a peer if locked as one,
    else a task under .tasks, else a feature;
    (None, None) for any other .git folder or file."""
    if (checkout / ".git").is_dir():
        repo = next(
            (repo for repo in workspace.repos if path(workspace, repo).resolve() == checkout), None
        )
        return ("primary", repo) if repo else (None, None)
    gitdir = gitdir_of(checkout)
    repo = repo_of(workspace, gitdir) if gitdir is not None and is_linked(gitdir) else None
    if repo is None:
        return None, None
    assert gitdir is not None
    return ("peer" if locked_as_peer(gitdir) else "task" if in_tasks else "feature"), repo


def place(workspace: Workspace, directory: str | Path) -> Place:
    """A checkout of no kind under a top-level dot folder other than .tasks has no place."""
    root = workspace.root.resolve()
    parts = Path(directory).resolve().relative_to(root).parts
    checkout = checkout_root(directory, top=root)
    rel = checkout.relative_to(root).parts if checkout else ()
    found, repo = kind(workspace, checkout, rel[0] == TASKS) if checkout else (None, None)
    # .notes, .epicycle and the harness's folders hold no layout checkout;
    # a branch folder opens with no dot, as git refuses such a branch name.
    if checkout is None or (found is None and rel[0].startswith(".") and rel[0] != TASKS):
        if parts[:1] == (TASKS,):
            return Place(
                workspace,
                folder=parts[1] if len(parts) > 1 else None,
                task=parts[2] if len(parts) > 2 else None,
            )
        return Place(workspace, folder=parts[0] if parts and not parts[0].startswith(".") else None)
    laid, folder, task = laid_out(workspace, rel) if found else (None, None, None)
    if laid is not None and laid != repo:
        folder, task = None, None
    return Place(workspace, checkout, repo, folder, task, found)


def stray_workspace(checkout: str | Path) -> Path | None:
    """The root of the workspace holding the primary checkout of the linked worktree at checkout,
    where that workspace holds no checkout; None otherwise."""
    gitdir = gitdir_of(Path(checkout))
    if gitdir is None or not is_linked(gitdir):
        return None
    common = common_dir(gitdir)
    found = find_workspace(common.parent) if common.name == ".git" else None
    checkout = Path(checkout).resolve()
    if found is None or found == checkout or found in checkout.parents:
        return None
    return found if repo_of(read_workspace(found), gitdir) else None


def subfolders(folder: Path, dot: bool = True) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(f for f in folder.iterdir() if f.is_dir() and (dot or not f.name.startswith(".")))


def bases(workspace: Workspace) -> list[Path]:
    root = workspace.root.resolve()
    return subfolders(root, dot=False) + [
        task for folder in subfolders(root / TASKS) for task in subfolders(folder)
    ]


def linked_places(workspace: Workspace, repo: str) -> list[Path]:
    return [base / repo for base in bases(workspace) if (base / repo / ".git").is_file()]


def moved_worktrees(workspace: Workspace, repo: str) -> list[tuple[Path, Path]]:
    """(place, recorded path) of each linked worktree that git records outside the workspace
    though a layout place holds it, as after a move of the workspace:
    its .git file names the admin dir of that name."""
    root = workspace.root.resolve()
    admins = Path(path(workspace, repo)) / ".git" / "worktrees"
    out = []
    for place in linked_places(workspace, repo):
        try:
            text = (place / ".git").read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        named = Path(text[len("gitdir:") :].strip()) if text.startswith("gitdir:") else None
        if named is None or named.parent.name != "worktrees":
            continue
        try:
            recorded = Path(
                (admins / named.name / "gitdir").read_text(encoding="utf-8").strip()
            ).parent
        except (OSError, ValueError):
            continue
        if recorded.is_absolute() and recorded != root and root not in recorded.parents:
            out.append((place, recorded))
    return out


def checkouts(workspace: Workspace) -> Iterator[Place]:
    """A folder that a link resolves outside the workspace holds no checkout."""
    root = workspace.root.resolve()
    for base in bases(workspace):
        for candidate in (base / repo for repo in workspace.repos):
            resolved = candidate.resolve()
            if resolved != root and root not in resolved.parents:
                continue
            found = place(workspace, candidate)
            if found.kind and found.root == candidate:
                yield found
