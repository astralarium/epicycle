"""Where a workspace's checkouts sit: a checkout's path, and a directory's place in the layout.

One repo:      <ws>/main, <ws>/<branch folder>, <ws>/.tasks/<branch folder>/<task>
Several repos: each of those with /<repo> appended.

Reads the filesystem alone and runs no git. Reads of the workspace's epicycle.json the fields
it needs alone, leniently: lib/epicycle/config.py holds its schema.
"""

import json
from pathlib import Path

CONFIG = "epicycle.json"
# A folder name the layout keeps for the workspace's local notes.
RESERVED = ".plans"
# The workspace pin running the kit's primary checkout in place.
MAIN = "main"
PRIMARY = "main"
TASKS = ".tasks"
# The lock reason of a peer: `git worktree add --detach --lock --reason "epicycle peer"`.
PEER_LOCK = "epicycle peer"


class LayoutError(Exception):
    """A checkout the layout has no place for; the message says why."""


def branch_folder(branch):
    """The folder of a branch: its name with / as -."""
    folder = branch.replace("/", "-")
    if folder in ("", ".", "..", PRIMARY, RESERVED):
        raise LayoutError(f"branch {branch!r} takes the folder {folder!r}, which the layout keeps")
    return folder


class Workspace:
    """A workspace's root folder and the fields of its epicycle.json the layout and the launcher
    read.

    root     the workspace folder
    repos    repo name -> its entry
    version  the pin's version, as written; None where unpinned
    commit   the pin's commit, as written; None where unpinned
    """

    def __init__(self, root, repos, version=None, commit=None):
        self.root, self.repos, self.version, self.commit = Path(root), repos, version, commit


def read_config(folder):
    """The JSON object of folder's epicycle.json; None where folder holds none."""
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


def workspace_repos(folder):
    """The repos of folder's epicycle.json; None where it holds none. A config there that fails
    to parse, or whose repos is no non-empty object, is refused."""
    data = read_config(folder)
    if data is None or "repos" not in data:
        return None
    if not isinstance(data["repos"], dict) or not data["repos"]:
        raise LayoutError(f"{Path(folder) / CONFIG}: repos must be a non-empty object, repo name to its entry")
    return data["repos"]


def read_workspace(root):
    """The Workspace at root; any other field of its config is left to config.load_workspace."""
    repos = workspace_repos(root)
    if repos is None:
        raise LayoutError(f"{Path(root) / CONFIG} holds no repos")
    data = read_config(root)
    return Workspace(root, dict(repos), data.get("version"), data.get("commit"))


def several(workspace):
    return len(workspace.repos) > 1


def path(workspace, repo, branch=None, task=None):
    """The path of repo's checkout: the primary without branch, else the branch's feature
    worktree, or with task its task worktree."""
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
        folder = workspace.root / TASKS / branch_folder(branch) / task
    return folder / repo if several(workspace) else folder


class Place:
    """A directory's place in its workspace. Each field is None where the place has none.

    workspace  the Workspace holding the directory
    root       the checkout's root folder
    repo       the checkout's repo
    folder     the branch folder: main for a primary
    task       the task folder's name, for a task worktree and the peers beside it
    kind       primary, feature, task or peer
    """

    def __init__(self, workspace, root=None, repo=None, folder=None, task=None, kind=None):
        self.workspace, self.root, self.repo = workspace, root, repo
        self.folder, self.task, self.kind = folder, task, kind


def is_workspace(folder):
    """Whether folder is a workspace: no checkout itself, it holds an epicycle.json with repos
    and the primary checkout of a listed repo."""
    if (folder / ".git").exists():
        return False
    repos = workspace_repos(folder)
    if repos is None:
        return False
    primaries = [folder / PRIMARY] if len(repos) == 1 else [folder / PRIMARY / repo for repo in repos]
    return any((primary / ".git").exists() for primary in primaries)


def find_workspace(directory):
    """The root of the workspace holding directory, found by walking up; None outside one."""
    start = Path(directory).resolve()
    return next((folder for folder in (start, *start.parents) if is_workspace(folder)), None)


def locked_as_peer(root):
    """Whether the worktree at root is locked with the peer's reason, read from its .git file."""
    try:
        text = (root / ".git").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    if not text.startswith("gitdir:"):
        return False
    gitdir = root / text[len("gitdir:"):].strip()
    try:
        return (gitdir / "locked").read_text(encoding="utf-8").strip() == PEER_LOCK
    except (OSError, ValueError):
        return False


def kind(root, in_tasks):
    """A checkout's kind: a .git directory makes the primary, the peer lock a peer, else the
    place: a task under .tasks, a feature elsewhere."""
    dotgit = root / ".git"
    if dotgit.is_dir():
        return "primary"
    if not dotgit.is_file():
        return None
    if locked_as_peer(root):
        return "peer"
    return "task" if in_tasks else "feature"


def locate(directory):
    """The Place of directory; None outside a workspace."""
    root = find_workspace(directory)
    return None if root is None else place(read_workspace(root), directory)


def place(workspace, directory):
    """The Place of directory in workspace."""
    root = workspace.root.resolve()
    parts = Path(directory).resolve().relative_to(root).parts
    if parts[:1] == (TASKS,):
        if len(parts) < 3:
            return Place(workspace, folder=parts[1] if len(parts) == 2 else None)
        folder, task, rest = parts[1], parts[2], parts[3:]
        base = root / TASKS / folder / task
    elif not parts or parts[0].startswith("."):
        # .plans, .epicycle and the harness's folders hold no checkout; a branch folder opens
        # with no dot, as git refuses such a branch name.
        return Place(workspace)
    else:
        folder, task, rest = parts[0], None, parts[1:]
        base = root / folder
    if several(workspace):
        repo = rest[0] if rest and rest[0] in workspace.repos else None
        checkout = base / repo if repo else None
    else:
        repo = next(iter(workspace.repos), None)
        checkout = base if repo else None
    found = kind(checkout, task is not None) if checkout else None
    if found is None:
        return Place(workspace, folder=folder, task=task)
    return Place(workspace, checkout, repo, folder, task, found)


def subfolders(folder, dot=True):
    if not folder.is_dir():
        return []
    return sorted(f for f in folder.iterdir() if f.is_dir() and (dot or not f.name.startswith(".")))


def checkouts(workspace):
    """The Place of each checkout in the layout's folders: primaries, features, tasks, peers."""
    root = workspace.root.resolve()
    bases = subfolders(root, dot=False)
    bases += [task for folder in subfolders(root / TASKS) for task in subfolders(folder)]
    for base in bases:
        for candidate in ([base / repo for repo in workspace.repos] if several(workspace) else [base]):
            found = place(workspace, candidate)
            if found.kind and found.root == candidate:
                yield found
