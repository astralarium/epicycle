"""Where a workspace's checkouts sit: a checkout's path, and a directory's place in the layout.

Each checkout sits under its repo's name, one repo or several: <ws>/main/<repo>,
<ws>/<branch folder>/<repo>, <ws>/.tasks/<branch folder>/<repo>-<n>.<k>/<repo>.

Reads the filesystem alone and runs no git. Reads of the workspace's epicycle.json the fields
it needs alone, leniently: lib/epicycle/config.py holds its schema.
"""

import json
import os
import re
from pathlib import Path

CONFIG = "epicycle.json"
# The workspace pin running the kit's primary checkout in place.
MAIN = "main"
# The folder of the primary checkouts.
PRIMARY = "main"
TASKS = ".tasks"
# A repo name, its folder: letters, digits, ., _ and -, opening with neither . nor -.
REPO_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
# A task id: task k of the repo's feature issue n.
TASK = re.compile(rf"(?P<repo>{REPO_PATTERN})#(?P<number>[0-9]+\.[0-9]+)")
TASK_FORM = "<repo>#<n>.<k>"
# The workspace's folder of version folders, <ws>/.epicycle/<version>/.
VERSIONS = ".epicycle"
# The lock reason of a peer: `git worktree add --detach --lock --reason "epicycle peer"`.
PEER_LOCK = "epicycle peer"


def cache_folder():
    """The kit's cache folder, an absolute real path: EPICYCLE_CACHE, else
    $XDG_CACHE_HOME/epicycle, else ~/.cache/epicycle."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(os.path.realpath(os.environ.get("EPICYCLE_CACHE") or os.path.join(base, "epicycle")))


class LayoutError(Exception):
    """A checkout the layout has no place for; the message says why."""


def branch_folder(branch):
    """The folder of a branch: its name with / as -."""
    folder = branch.replace("/", "-")
    if folder in ("", ".", "..", PRIMARY):
        raise LayoutError(f"branch {branch!r} takes the folder {folder!r}, which the layout keeps")
    return folder


def task_folder(task):
    """The folder name of task, also its branch's last part: its # as -."""
    return task.replace("#", "-")


def task_issue(task):
    """The issue number n of the task id task, <repo>#<n>.<k>."""
    return int(TASK.fullmatch(task)["number"].partition(".")[0])


def folder_task(folder):
    """The task id of a task folder's name: its last - as #; None for a name outside the form."""
    repo, dash, number = folder.rpartition("-")
    task = f"{repo}#{number}"
    return task if dash and TASK.fullmatch(task) else None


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
    to parse, or whose repos is no object, is refused."""
    data = read_config(folder)
    if data is None or "repos" not in data:
        return None
    if not isinstance(data["repos"], dict):
        raise LayoutError(f"{Path(folder) / CONFIG}: repos must be an object, repo name to its entry")
    return data["repos"]


def read_workspace(root):
    """The Workspace at root; any other field of its config is left to config.load_workspace."""
    repos = workspace_repos(root)
    if repos is None:
        raise LayoutError(f"{Path(root) / CONFIG} holds no repos")
    data = read_config(root)
    return Workspace(root, dict(repos), data.get("version"), data.get("commit"))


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
        folder = workspace.root / TASKS / branch_folder(branch) / task_folder(task)
    return folder / repo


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
    """Whether folder is a workspace: no checkout itself, it holds an epicycle.json with repos.
    Inside a checkout, as a fixture sits, it also holds the primary checkout of a listed repo."""
    if (folder / ".git").exists():
        return False
    repos = workspace_repos(folder)
    if repos is None:
        return False
    return checkout_root(folder) is None or any((folder / PRIMARY / repo / ".git").exists() for repo in repos)


def find_workspace(directory):
    """The root of the workspace holding directory, found by walking up; None outside one."""
    start = Path(directory).resolve()
    return next((folder for folder in (start, *start.parents) if is_workspace(folder)), None)


def gitdir_of(root):
    """The git dir of the checkout at root, read as files: its .git folder, else the folder its
    .git file names (a relative path is relative to root); None where it names none."""
    dotgit = root / ".git"
    if dotgit.is_dir():
        return dotgit
    try:
        text = dotgit.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    if not text.startswith("gitdir:"):
        return None
    return (root / text[len("gitdir:"):].strip()).resolve()


def common_dir(gitdir):
    """The common dir of a git dir: the folder its commondir file names, else the git dir itself."""
    try:
        text = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return gitdir.resolve()
    return (gitdir / text).resolve()


def locked_as_peer(gitdir):
    """Whether the worktree of gitdir is locked with the peer's reason."""
    try:
        return (gitdir / "locked").read_text(encoding="utf-8").strip() == PEER_LOCK
    except (OSError, ValueError):
        return False


def checkout_root(directory, top=None):
    """The root of the git checkout holding directory: the nearest folder up holding .git, as git
    finds it, read as files. The walk stops at top, where given, and at each folder of
    GIT_CEILING_DIRECTORIES above directory. None outside a checkout."""
    start = Path(directory).resolve()
    ceilings = {Path(folder).resolve() for folder in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
                if folder}
    for folder in (start, *start.parents):
        if folder == top or (folder != start and folder in ceilings):
            return None
        if (folder / ".git").exists():
            return folder
    return None


def is_linked(gitdir):
    """gitdir is a linked worktree's admin dir, which names the common dir in commondir; a
    submodule's or a separate git dir holds none."""
    return (gitdir / "commondir").is_file()


def linked_worktrees(primary):
    """The root of each linked worktree of the primary checkout at primary, read as files: each
    admin dir's gitdir file names the worktree's .git file."""
    out = []
    for admin in sorted((Path(primary) / ".git" / "worktrees").glob("*")):
        try:
            dotgit = Path((admin / "gitdir").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        out.append((admin / dotgit).parent if not dotgit.is_absolute() else dotgit.parent)
    return out


def locate(directory):
    """The Place of directory; None outside a workspace."""
    root = find_workspace(directory)
    return None if root is None else place(read_workspace(root), directory)


def laid_out(workspace, parts):
    """(repo, branch folder, task) of the checkout at the parts of its path under the workspace
    root, where they match a place of the layout; (None, None, None) elsewhere."""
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


def repo_of(workspace, gitdir):
    """The repo whose primary checkout holds the common dir of gitdir; None for none."""
    common = common_dir(gitdir)
    return next((repo for repo in workspace.repos if (path(workspace, repo) / ".git").resolve() == common), None)


def kind(workspace, checkout, in_tasks):
    """(kind, repo) of the checkout at checkout: the primary at a listed repo's primary path; a
    linked worktree of a listed repo a peer by its lock, else a task under .tasks, a feature
    elsewhere; (None, None) for any other .git folder or file."""
    if (checkout / ".git").is_dir():
        repo = next((repo for repo in workspace.repos if path(workspace, repo).resolve() == checkout), None)
        return ("primary", repo) if repo else (None, None)
    gitdir = gitdir_of(checkout)
    repo = repo_of(workspace, gitdir) if gitdir is not None and is_linked(gitdir) else None
    if repo is None:
        return None, None
    return ("peer" if locked_as_peer(gitdir) else "task" if in_tasks else "feature"), repo


def place(workspace, directory):
    """The Place of directory in workspace: its checkout is the nearest folder up holding .git, below
    the workspace root; kind() gives its kind and repo, the layout its branch folder and task where
    it sits at a place of the layout. Under a top-level dot folder other than .tasks a checkout
    of no kind holds no place."""
    root = workspace.root.resolve()
    parts = Path(directory).resolve().relative_to(root).parts
    checkout = checkout_root(directory, top=root)
    rel = checkout.relative_to(root).parts if checkout else ()
    found, repo = kind(workspace, checkout, rel[0] == TASKS) if checkout else (None, None)
    # .notes, .epicycle and the harness's folders hold no checkout of the layout's; a branch folder
    # opens with no dot, as git refuses such a branch name.
    if checkout is None or (found is None and rel[0].startswith(".") and rel[0] != TASKS):
        if parts[:1] == (TASKS,):
            return Place(workspace, folder=parts[1] if len(parts) > 1 else None,
                         task=parts[2] if len(parts) > 2 else None)
        return Place(workspace, folder=parts[0] if parts and not parts[0].startswith(".") else None)
    laid, folder, task = laid_out(workspace, rel) if found else (None, None, None)
    if laid is not None and laid != repo:
        folder, task = None, None
    return Place(workspace, checkout, repo, folder, task, found)


def stray_workspace(checkout):
    """The root of the workspace holding the primary checkout of the linked worktree at checkout,
    where that workspace holds no checkout; None for any other checkout."""
    gitdir = gitdir_of(Path(checkout))
    if gitdir is None or not is_linked(gitdir):
        return None
    common = common_dir(gitdir)
    found = find_workspace(common.parent) if common.name == ".git" else None
    checkout = Path(checkout).resolve()
    if found is None or found == checkout or found in checkout.parents:
        return None
    return found if repo_of(read_workspace(found), gitdir) else None


def subfolders(folder, dot=True):
    if not folder.is_dir():
        return []
    return sorted(f for f in folder.iterdir() if f.is_dir() and (dot or not f.name.startswith(".")))


def bases(workspace):
    """Each folder of the layout holding checkouts: main, each branch folder, each task folder."""
    root = workspace.root.resolve()
    return subfolders(root, dot=False) + [task for folder in subfolders(root / TASKS) for task in subfolders(folder)]


def linked_places(workspace, repo):
    """Each place of the layout holding a linked worktree's .git file under repo's name, read as files."""
    return [base / repo for base in bases(workspace) if (base / repo / ".git").is_file()]


def moved_worktrees(workspace, repo):
    """(its place, the path git records) of each linked worktree of repo's primary checkout that git
    records outside the workspace while a place of the layout holds it: its .git file names the
    admin dir of that name, as after a move of the workspace."""
    root = workspace.root.resolve()
    admins = Path(path(workspace, repo)) / ".git" / "worktrees"
    out = []
    for place in linked_places(workspace, repo):
        try:
            text = (place / ".git").read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        named = Path(text[len("gitdir:"):].strip()) if text.startswith("gitdir:") else None
        if named is None or named.parent.name != "worktrees":
            continue
        try:
            recorded = Path((admins / named.name / "gitdir").read_text(encoding="utf-8").strip()).parent
        except (OSError, ValueError):
            continue
        if recorded.is_absolute() and recorded != root and root not in recorded.parents:
            out.append((place, recorded))
    return out


def checkouts(workspace):
    """The Place of each checkout in the layout's folders: primaries, features, tasks, peers. A
    folder resolving outside the workspace, through a link, holds none."""
    root = workspace.root.resolve()
    for base in bases(workspace):
        for candidate in (base / repo for repo in workspace.repos):
            resolved = candidate.resolve()
            if resolved != root and root not in resolved.parents:
                continue
            found = place(workspace, candidate)
            if found.kind and found.root == candidate:
                yield found
