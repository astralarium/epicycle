"""Paths of a workspace's checkouts, and a directory's place among them."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
from pathlib import Path
from typing import NamedTuple

from . import environment

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any

CONFIG = "epicycle.json"
PRIMARY = "main"
TASKS = ".tasks"
# A repo name: letters, digits, `.`, `_` and `-`, not opening with `.` or `-`.
REPO_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
OWNER_REPO = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
# A task's name in the text of its own repo.
NUMBERS = r"[1-9][0-9]*\.[1-9][0-9]*"
NAME = rf"#{NUMBERS}"
# A task as commands print it.
TASK = re.compile(rf"(?P<repo>{REPO_PATTERN})(?P<name>{NAME})")
# A task as a user types it: the repo's folder, its owner/repo on the host or neither.
TYPED_TASK = re.compile(
    rf"(?:(?:(?P<own>{OWNER_REPO})|(?P<repo>{REPO_PATTERN}))?#)?(?P<digits>{NUMBERS})"
)
TASK_FORM = "<repo>#<n>.<k>"
# The folder of epc's own files in the workspace.
LOCAL = ".epicycle"
# The folder of the workspace that leads an agent's PATH.
SHIMS = f"{LOCAL}/shims"
# The lock reason of a peer.
PEER_LOCK = "epicycle peer"
# Opens the lock reason of a worktree epc has yet to finish, its setup included.
UNFINISHED = "epicycle unfinished"
# What unfinished_reason writes, and its forms without the start or the number.
UNFINISHED_FORM = re.compile(rf"{UNFINISHED}( peer)?(?: ([0-9]+)(?: (\S+))?)?")
# The scheme of a URL whose user part may hold a password, after a remote helper's `<word>::`.
SCHEME = r"(?i)((?:\w+::)?(?:https?|ftps?)://)"
URL_USER = re.compile(SCHEME + r"[^/?#]*@")
# The same in a text, where whitespace ends the URL.
TEXT_USER = re.compile(SCHEME + r"[^/?#\s]*@")


def bare_url(url: str) -> str:
    """url without the user part of an http, https, ftp or ftps URL.
    Any other URL is unchanged: the user of an ssh URL names an account."""
    found = URL_USER.match(url)
    return found[1] + url[found.end() :] if found else url


def bare_text(text: str) -> str:
    """text with each URL in it as bare_url gives it."""
    return TEXT_USER.sub(r"\1", text)


def cache_folder() -> Path:
    base = environment.XDG_CACHE_HOME.read() or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(os.path.realpath(environment.CACHE.read() or os.path.join(base, "epicycle")))


class LayoutError(Exception):
    """A layout refusal; the message says why."""


def os_reason(error: OSError) -> str:
    """The error on one line, with its path where it has one."""
    reason = error.strerror or " ".join(str(error).split())
    return f"{reason}: {error.filename}" if error.filename else reason


class Task(str):
    """A task's name as commands print it, <repo>#<n>.<k>.

    repo    the repo's folder
    number  the feature issue's number, n
    k       the task's number in its issue
    name    #<n>.<k>, the name in the text of the task's own repo
    """

    repo: str
    number: int
    k: int
    name: str

    def __new__(cls, repo: str, name: str = "") -> Task:
        text = repo + name
        match = TASK.fullmatch(text)
        assert match is not None, text
        self = super().__new__(cls, text)
        self.repo, self.name = match["repo"], match["name"]
        self.number, self.k = map(int, self.name[1:].split("."))
        return self


def task(text: str) -> Task | None:
    """None for text that is no <repo>#<n>.<k>."""
    return Task(text) if TASK.fullmatch(text) else None


def task_folder(task: str) -> str:
    return task.replace("#", "-")


def folder_task(folder: str) -> Task | None:
    """None for a name outside the form."""
    repo, dash, number = folder.rpartition("-")
    return task(f"{repo}#{number}") if dash else None


class Workspace:
    """A workspace's root and the epicycle.json fields the layout reads.

    root   the workspace folder
    repos  repo name -> its entry
    """

    def __init__(self, root: str | Path, repos: dict[str, Any]) -> None:
        self.root, self.repos = Path(root), repos


def refuse_read_only(path: Path) -> None:
    if path.exists() and not os.access(path, os.W_OK):
        raise LayoutError(
            f"cannot write {path}, a read-only file; run `chmod u+w {shlex.quote(str(path))}`"
        )


def write_whole(path: str | Path, text: str, mode: int | None = None) -> None:
    """Replaces the file at path, so a reader meets the former text or all of the new one.
    A link stays, and its target is replaced.
    mode None keeps the file's mode and gives a new file the umask's.
    A failure leaves the former file, and a file the user may not write is refused."""
    import tempfile

    path = Path(os.path.realpath(path))
    refuse_read_only(path)
    if mode is None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """The object of a JSON text; as object_pairs_hook, it refuses a key that is there twice."""
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"it has the key `{key}` twice")
        found[key] = value
    return found


def read_config(folder: str | Path) -> dict[str, Any] | None:
    """None where nothing is at the config's path; refuses anything there but a readable file."""
    path = Path(folder) / CONFIG
    try:
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not path.is_file():
            raise LayoutError(
                f"cannot read {path}: it is a folder, a broken link or not a regular file"
            )
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    except OSError as error:
        raise LayoutError(f"cannot read {path}: {error.strerror}") from None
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
        raise LayoutError(f"{Path(root) / CONFIG} has no repos")
    return Workspace(root, dict(repos))


def folder(workspace: Workspace, branch: str) -> Path:
    """Refuses a name whose first part is main in any case, the primaries' folder,
    and a name holding an empty, `.` or `..` part."""
    parts = branch.split("/")
    if parts[0].lower() == PRIMARY:
        raise LayoutError(
            f"branch {branch!r} needs a folder under {PRIMARY}, which is for the primary checkouts"
        )
    if any(part in ("", ".", "..") for part in parts):
        raise LayoutError(f"branch {branch!r} has an empty, `.` or `..` part")
    return workspace.root / branch


def task_home(workspace: Workspace, branch: str) -> Path:
    """The folder of branch's task folders."""
    return workspace.root / TASKS / folder(workspace, branch).relative_to(workspace.root)


def path(
    workspace: Workspace, repo: str, branch: str | None = None, task: str | None = None
) -> Path:
    if repo not in workspace.repos:
        raise LayoutError(f"the workspace has no repo {repo!r}")
    if branch is None:
        if task is not None:
            raise LayoutError(f"task {task!r} needs its feature branch")
        base = workspace.root / PRIMARY
    elif task is None:
        base = folder(workspace, branch)
    else:
        if task in ("", ".", "..") or "/" in task:
            raise LayoutError(f"task {task!r} is not a folder name")
        base = task_home(workspace, branch) / task_folder(task)
    return base / repo


class Place:
    """A directory's place in its workspace.
    Each field is None where the place has none.

    workspace  the Workspace holding the directory
    root       the checkout's root folder
    repo       the checkout's repo
    folder     the branch folder's path below the root, `/` between its parts: main for a primary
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


def holds_primary(folder: Path, repo: str) -> bool:
    """Whether folder's own main/ holds repo's primary checkout.
    Commits can hold a symlink or a repo name leading to a checkout elsewhere, which is none."""
    primary = folder.resolve() / PRIMARY / repo
    return Path(repo).name == repo and (primary / ".git").is_dir() and primary.resolve() == primary


def is_primary(checkout: Path) -> bool:
    """Whether checkout is a primary by its place, main/<name> beside a config of any content."""
    root = checkout.parent.parent
    return os.path.lexists(root / CONFIG) and holds_primary(root, checkout.name)


def is_relative_path(url: str) -> bool:
    colon, slash = url.find(":"), url.find("/")
    return (
        "://" not in url
        and not (colon != -1 and (slash == -1 or colon < slash))
        and not os.path.isabs(url)
    )


def listed_url(folder: str | Path, url: str) -> str:
    """url, a remote URL that git reads from folder, as a config lists it:
    a path under ~ or relative to folder made absolute."""
    if not is_relative_path(url):
        return url
    return str((Path(folder) / os.path.expanduser(url)).resolve())


def has_checkout(primary: Path) -> bool:
    """Whether the primary checkout is there: a folder with a .git folder."""
    return (primary / ".git").is_dir()


def is_home(folder: Path) -> bool:
    """Whether folder is the user's home folder, by any path that leads to it."""
    try:
        return os.path.samefile(folder, os.path.expanduser("~"))
    except OSError:
        return False


def check_home(folder: Path) -> None:
    """Refuses the home folder as a new workspace."""
    if is_home(folder):
        raise LayoutError(f"{folder.resolve()} is your home folder; choose another folder")


def inside_home(folder: Path, home: Path) -> str:
    return f"{folder} is inside the checkout {home}, your home folder"


def below_ceiling(ceiling: Path, command: str) -> str:
    """command run so that it finds no checkout at ceiling or above."""
    return f"GIT_CEILING_DIRECTORIES={shlex.quote(str(ceiling))} {command}"


def new_folder(parent: Path) -> str:
    """What stands in a command for a folder that the reader chooses."""
    return f"<a new folder in {parent}>"


def clone_below(top: Path, urls: str, to: str) -> str:
    """The command making a workspace of urls in the folder to, inside the checkout top."""
    return below_ceiling(top, f"epc clone {urls} --dir {to}")


def is_workspace(folder: Path) -> bool:
    """The home folder never is: its .claude/settings.json is the user's own.
    A folder inside a checkout, as a fixture sits,
    must also hold a listed repo's primary checkout,
    or where its config cannot be read, which is refused, any primary checkout:
    commits can hold the config, but no checkout."""
    if (folder / ".git").exists() or is_home(folder):
        return False
    try:
        repos = workspace_repos(folder)
    except LayoutError:
        primaries = subfolders(folder / PRIMARY)
        if checkout_root(folder) is None or any(holds_primary(folder, p.name) for p in primaries):
            raise
        return False
    if repos is None:
        return False
    return checkout_root(folder) is None or any(holds_primary(folder, repo) for repo in repos)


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


def submodule_repos(gitdir: Path) -> Iterator[Path]:
    """The git dir of each submodule, nested ones included, that gitdir keeps."""
    for folder, subfolders, files in os.walk(gitdir / "modules"):
        if "HEAD" in files:
            yield Path(folder)
            subfolders[:] = [name for name in subfolders if name == "modules"]


def common_dir(gitdir: Path) -> Path:
    try:
        text = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return gitdir.resolve()
    return (gitdir / text).resolve()


def lock_reason(gitdir: Path) -> str:
    """Empty for no lock, or one without a reason."""
    try:
        return (gitdir / "locked").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


class Mark(NamedTuple):
    """What a worktree's lock says of the worktree.

    peer        it is a peer
    unfinished  epc has yet to finish it
    pid, start  the run adding it, where unfinished and the reason names it: else None and ""
    user        the lock is not epc's
    """

    peer: bool = False
    unfinished: bool = False
    pid: int | None = None
    start: str = ""
    user: bool = False


def read_mark(reason: str | None, branch: str | None = None) -> Mark:
    """reason: the reason of git's lock on a worktree; None where it has no lock.
    branch: the worktree's branch; None where detached.
    An unfinished worktree on a branch is no peer: a run that stopped as it took a peer
    leaves the peer's reason behind."""
    if reason is None:
        return Mark()
    reason = reason.strip()
    if reason == PEER_LOCK:
        return Mark(peer=True)
    found = UNFINISHED_FORM.fullmatch(reason)
    if not found:
        return Mark(user=True)
    peer, pid, start = found.groups()
    return Mark(bool(peer) and branch is None, True, int(pid) if pid else None, start or "")


def unfinished_reason(peer: bool, pid: int, start: str) -> str:
    """start: as lock.started gives it for pid."""
    return " ".join(filter(None, (UNFINISHED, "peer" if peer else "", str(pid), start)))


def mark_of(gitdir: Path) -> Mark:
    """The Mark of the linked worktree whose git dir is gitdir."""
    reason = lock_reason(gitdir) if (gitdir / "locked").exists() else None
    mark = read_mark(reason)
    if not (mark.peer and mark.unfinished):
        return mark
    from .git import read_git  # git imports this module

    # Git alone can read HEAD in a reftable repo.
    head = read_git(f"--git-dir={gitdir}", "symbolic-ref", "-q", "HEAD", cwd=gitdir)
    return read_mark(reason, head)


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


def admin_records(primary: str | Path) -> list[tuple[Path, Path]]:
    """(admin folder, recorded worktree path) of each linked worktree of primary.
    Reads files: each admin folder's gitdir file names the worktree's .git file."""
    out = []
    for admin in sorted((Path(primary) / ".git" / "worktrees").glob("*")):
        recorded = recorded_path(admin)
        if recorded is not None:
            out.append((admin, recorded))
    return out


def recorded_path(admin: Path) -> Path | None:
    """The worktree path admin's gitdir file records; None where it reads none."""
    try:
        dotgit = Path((admin / "gitdir").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return Path(os.path.normpath(admin / dotgit)).parent


def as_recorded(root: Path, checkout: Path) -> Path:
    """The path git records for the linked worktree at checkout, where that path is checkout's
    folder; else checkout.
    A disk folding case takes a directory in another case than the branch's."""
    gitdir = gitdir_of(checkout)
    recorded = None if gitdir is None else recorded_path(gitdir)
    if recorded is None:
        return checkout
    recorded = Path(os.path.realpath(recorded))
    try:
        same = os.path.samefile(recorded, checkout)
    except OSError:
        return checkout
    return recorded if same and root in recorded.parents else checkout


def linked_worktrees(primary: str | Path) -> list[Path]:
    return [recorded for _, recorded in admin_records(primary)]


def names_admin(folder: Path, admin: Path) -> bool:
    """Whether folder holds a .git file naming an admin folder of admin's name."""
    if not (folder / ".git").is_file():
        return False
    named = gitdir_of(folder)
    return named is not None and (named.parent.name, named.name) == ("worktrees", admin.name)


class Record:
    """Git's record of one linked worktree.

    admin     the record's folder under the primary's .git/worktrees
    recorded  the worktree path git records
    path      where the worktree sits: recorded, else its place after a move of the workspace
    """

    def __init__(self, admin: Path, recorded: Path, path: Path) -> None:
        self.admin, self.recorded, self.path = admin, recorded, path

    @property
    def gone(self) -> bool:
        return not names_admin(self.path, self.admin)

    @property
    def user_locked(self) -> bool:
        return mark_of(self.admin).user


def moved_to(root: Path, admin: Path, recorded: Path) -> Path:
    """Where the worktree of admin, recorded at the path recorded, is now, as a resolved path.
    A path outside root is taken for stale, as after the workspace moved:
    the longest end of it that under root holds the worktree of admin replaces it.
    Returns recorded where no end does."""
    resolved = Path(os.path.realpath(recorded))
    if root in resolved.parents:
        return resolved
    for start in range(1, len(recorded.parts)):
        place = Path(os.path.realpath(root.joinpath(*recorded.parts[start:])))
        if root in place.parents and names_admin(place, admin):
            return place
    return resolved


def records(workspace: Workspace, repo: str) -> list[Record]:
    root = workspace.root.resolve()
    return [
        Record(admin, recorded, moved_to(root, admin, recorded))
        for admin, recorded in admin_records(path(workspace, repo))
    ]


def locate(directory: str | Path) -> Place | None:
    root = find_workspace(directory)
    return None if root is None else place(read_workspace(root), directory)


def laid_out(
    workspace: Workspace, parts: tuple[str, ...]
) -> tuple[str, str, str | None] | tuple[None, None, None]:
    """(repo, branch folder, task) of the checkout at parts, its path under the workspace root,
    where parts match the layout; (None, None, None) elsewhere."""
    nowhere = (None, None, None)
    if len(parts) < 2 or parts[-1] not in workspace.repos:
        return nowhere
    if parts[0] == TASKS:
        branch, task = parts[1:-2], parts[-2]
    else:
        branch, task = parts[:-1], None
    # A branch name's parts open with no dot; below main/, only main/<repo> is a place.
    if not branch or any(part.startswith(".") for part in branch):
        return nowhere
    if task is None and branch[0].lower() == PRIMARY and branch != (PRIMARY,):
        return nowhere
    return parts[-1], "/".join(branch), task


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
    return ("peer" if mark_of(gitdir).peer else "task" if in_tasks else "feature"), repo


def place(workspace: Workspace, directory: str | Path) -> Place:
    """A checkout of no kind under a top-level dot folder other than .tasks has no place."""
    root = workspace.root.resolve()
    checkout = checkout_root(directory, top=root)
    if checkout is None:
        return Place(workspace)
    rel = checkout.relative_to(root).parts
    found, repo = kind(workspace, checkout, rel[0] == TASKS)
    if found is None:
        # .notes, .epicycle and the harness's folders hold no layout checkout.
        hidden = rel[0].startswith(".") and rel[0] != TASKS
        return Place(workspace) if hidden else Place(workspace, checkout)
    if found != "primary":
        checkout = as_recorded(root, checkout)
        rel = checkout.relative_to(root).parts
    laid, folder, task = laid_out(workspace, rel)
    if laid != repo:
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


def primary_of(workspace: Workspace, folder: Path) -> Path:
    """The primary checkout in workspace of the repo that folder is a linked worktree of;
    folder where it is none, or where workspace does not list the repo."""
    gitdir = gitdir_of(folder)
    repo = repo_of(workspace, gitdir) if gitdir is not None and is_linked(gitdir) else None
    return path(workspace, repo) if repo else folder


def subfolders(folder: Path, dot: bool = True) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(f for f in folder.iterdir() if f.is_dir() and (dot or not f.name.startswith(".")))


def gone_worktrees(workspace: Workspace, repo: str) -> list[Record]:
    return [record for record in records(workspace, repo) if record.gone]


def gone_line(primary: str | Path, record: Record, remove: str | None = None) -> str:
    """The line naming a gone record and its next step, by what is at its path:
    nothing, a folder whose .git file git can write again, or something else.
    remove: the command for a deleted folder, in place of git's."""
    from .git import run_git  # git imports this module

    dotgit = record.path / ".git"
    if record.path.is_dir() and not os.path.lexists(dotgit):
        return f"the worktree {record.recorded} has no .git file; run `epc sync`"
    if dotgit.is_file():
        return f"{dotgit} does not name git's record of the worktree; run `epc sync`"
    if os.path.lexists(record.recorded):
        return f"{record.recorded} is not the worktree that git records there; move it away"
    git = f"git -C {shlex.quote(str(primary))} worktree"
    force = "-f -f " if (record.admin / "locked").exists() else ""
    remove = remove or f"{git} remove {force}{shlex.quote(str(record.recorded))}"
    head = f"worktrees/{record.admin.name}/HEAD"
    found = run_git(["rev-parse", "-q", "--verify", "--short", f"{head}^{{commit}}"], primary)
    commit = found.stdout.strip()
    past = ("--not", "--branches", "--remotes")
    # A failure, as at a broken remote branch, leaves open whether another branch has the commit.
    alone = run_git(["rev-list", "-1", head, *past], primary)
    if commit and (alone.returncode or alone.stdout):
        keep = f"git -C {shlex.quote(str(primary))} branch <name> {commit}"
        remove = f"{keep}`, which keeps its commits, then `{remove}"
    return (
        f"git records a worktree at {record.recorded}, whose folder is gone: if it moved, run "
        f"`{git} repair <its new path>`; if it was deleted, run `{remove}`"
    )


def missed_worktrees(workspace: Workspace, repo: str) -> list[Record]:
    """The gone records of repo, but one the user locked:
    a lock marks a folder on a disk that is not always mounted."""
    return [record for record in gone_worktrees(workspace, repo) if not record.user_locked]


def linked_places(workspace: Workspace, repo: str) -> list[Path]:
    """The folder of each linked worktree of repo inside the workspace."""
    root = workspace.root.resolve()
    return [
        record.path
        for record in records(workspace, repo)
        if root in record.path.parents and not record.gone
    ]


def moved_worktrees(workspace: Workspace, repo: str) -> list[tuple[Path, Path]]:
    """(place, recorded path) of each linked worktree that git records outside the workspace
    though the workspace holds the worktree, as after a move of the workspace."""
    root = workspace.root.resolve()
    return [
        (record.path, record.recorded)
        for record in records(workspace, repo)
        if root in record.path.parents
        and root not in Path(os.path.realpath(record.recorded)).parents
    ]


def checkouts(workspace: Workspace) -> Iterator[Place]:
    """Each primary and linked worktree at a place of the layout:
    the root's folders by name, then the task folders.
    A folder that a link resolves outside the workspace holds no checkout."""
    root = workspace.root.resolve()
    order = list(workspace.repos)
    held: dict[Path, tuple[str, Path | None]] = {}  # root -> (repo, record's admin folder)
    for repo in order:
        primary = root / PRIMARY / repo
        if (primary / ".git").is_dir() and root in primary.resolve().parents:
            held[primary] = repo, None
        for record in records(workspace, repo):
            if root in record.path.parents and not record.gone:
                held[record.path] = repo, record.admin
    placed = {}
    for checkout, (repo, admin) in held.items():
        parts = checkout.relative_to(root).parts
        laid, folder, task = laid_out(workspace, parts)
        if laid is None:
            continue
        if laid != repo:
            folder, task = None, None
        kind = (
            "primary"
            if admin is None
            else "peer"
            if mark_of(admin).peer
            else "task"
            if parts[0] == TASKS
            else "feature"
        )
        found = Place(workspace, checkout, repo, folder, task, kind)
        placed[(parts[0] == TASKS, parts[:-1], order.index(laid))] = found
    yield from (placed[key] for key in sorted(placed))
