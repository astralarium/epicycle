"""What `epc sync` has to do, and what other commands read of a workspace, changing nothing."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Collection
from collections.abc import Container
from collections.abc import Iterable
from collections.abc import Iterator
from pathlib import Path

from . import config
from . import layout
from . import tracking
from . import workspace
from . import worktree
from .git import Failure
from .git import branch_config
from .git import default_branch
from .git import git
from .git import has_commit
from .git import has_origin
from .git import has_ref
from .git import is_ancestor
from .git import ls_remote
from .git import read_git
from .git import symref_target
from .git import task_branch
from .git import uncommitted_lines


def shared_records(primary: Path) -> Iterator[tuple[Path, Path, Path]]:
    """(record folder, worktree folder, repository) of each record of primary whose folder's
    .git file names a record of that other repository."""
    for record, folder in layout.admin_records(primary):
        if not (folder / ".git").is_file():
            continue
        named = layout.gitdir_of(folder)
        if named is None or not layout.is_linked(named):
            continue
        common = layout.common_dir(named)
        if common.is_dir() and not os.path.samefile(common, primary / ".git"):
            yield record, folder, common.parent if common.name == ".git" else common


def shared_line(ws: layout.Workspace) -> str | None:
    """The refusal of a workspace recording a worktree folder that belongs to another repository,
    which a repair of the record would take from that repository."""
    for primary in present_primaries(ws).values():
        found = next(shared_records(primary), None)
        if found is None:
            continue
        record, folder, owner = found
        line = f"{primary} records the worktree {folder}, which belongs to {owner}"
        if ws.root.resolve() in owner.parents:
            return (
                f"{line}; if the worktree moved, run `git -C {shlex.quote(str(primary))} worktree "
                f"repair <its new folder>`, else delete the stale record {record}"
            )
        return f"{line}; for a second workspace run `epc clone <url> --dir <folder>`"
    return None


def unstarted(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """Why the feature branch, whose commits its base holds, stays; None where it goes."""
    primary = layout.path(ws, repo)
    start = branch_config(primary, branch, worktree.START_KEY)
    if start is None:
        return (
            f"{branch} of {repo} has no recorded start commit, and its commits are all in its base; "
            f"run `epc worktree remove {shlex.quote(branch)}`"
        )
    if (
        has_ref(primary, f"refs/heads/{branch}")
        and git("rev-parse", f"refs/heads/{branch}", cwd=primary) == start
    ):
        return (
            f"{branch} of {repo} has no commits since it started; to remove it, run "
            f"`epc worktree remove {shlex.quote(branch)}`"
        )
    if has_origin(primary) and branch_config(primary, branch, "remote") is None:
        return (
            f"{branch} of {repo} does not track a branch of origin; run "
            f"`git -C {shlex.quote(str(primary))} push -u origin {shlex.quote(branch)}`, "
            f"or to remove it, `epc worktree remove {shlex.quote(branch)}`"
        )
    return None


def no_branch(folder: str) -> str:
    return f"a worktree in it is of a repo with no local branch {folder}"


def feature_folders(
    ws: layout.Workspace, listed: dict[str, list[worktree.Listed]]
) -> dict[str, str | None]:
    """Returns {branch folder: why it stays}; None for a folder that is its branch's feature.
    listed: repo -> the Listed of its worktrees."""
    out, others = {}, {}
    for place in layout.checkouts(ws):
        if (
            place.kind not in ("feature", "peer")
            or place.folder is None
            or place.task is not None
            or place.repo not in listed
        ):
            continue
        root = place.root
        assert root is not None
        entry = next(
            (item for item in listed[place.repo] if item.path == str(root.resolve())), None
        )
        if place.kind == "peer":
            # A killed removal left a peer unlocked: its folder goes even with no feature in it.
            if entry and not entry.locked:
                out.setdefault(place.folder, None)
            continue
        out.setdefault(place.folder, None)
        if entry and entry.branch:
            if entry.branch != place.folder:
                primary = layout.path(ws, place.repo)
                if worktree.has_branch(primary, place.folder):
                    said = worktree.switched(primary, root, entry.branch, place.folder)
                else:
                    said = (
                        f"{root} has {entry.branch} checked out, which belongs in another folder; "
                        f"run `epc convert --dry-run {shlex.quote(str(ws.root))}`"
                    )
                others.setdefault(place.folder, []).append(said)
        elif not worktree.has_branch(layout.path(ws, place.repo), place.folder):
            out[place.folder] = no_branch(place.folder)
    out.update({folder: "; ".join(reasons) for folder, reasons in others.items()})
    return dict(sorted(out.items()))


def task_names(
    ws: layout.Workspace, branch: str, listed: dict[str, list[worktree.Listed]]
) -> list[str]:
    names = {task.name for task in layout.subfolders(layout.task_home(ws, branch))}
    names |= {path.parent.name for path in worktree.open_tasks(ws, branch, listed)}
    return sorted(worktree.folder_task(name) or name for name in names)


def folder_removals(
    ws: layout.Workspace,
    branch: str,
    listed: dict[str, list[worktree.Listed]],
    opened: Collection[tuple[str, str]] = (),
) -> tuple[list[worktree.Removal], list[worktree.Removal], list[Refusal]]:
    """The worktrees that removing branch's feature folder deletes:
    (those of its task folders, those of the feature folder itself,
    (task or repo, a reason why a worktree of it must stay, a missing folder among them)).
    opened: as for work."""
    refusals, tasks, features = [], [], []

    def lost(found: worktree.Removal, name: str, removed: str) -> list[Refusal]:
        record = None if found.peer else worktree.gone_at(ws, found.repo, found.target)
        remove = f"epc worktree remove {shlex.quote(removed)}"
        return [(name, worktree.Gone(found.primary, record, remove))] if record else []

    for task in task_names(ws, branch, listed):
        for repo in listed:
            try:
                found = worktree.removal(ws, repo, branch, task, listed[repo])
            except Failure as error:
                refusals.append((task, error))
                continue
            if found:
                tasks.append(found)
                refusals += lost(found, task, task)
    for repo in listed:
        try:
            ended = () if (repo, branch) in opened else ("merged",)
            found = worktree.removal(
                ws, repo, branch, None, listed[repo], fetch=False, remote_base=True, ended=ended
            )
        except Failure as error:
            refusals.append((repo, error))
            continue
        if found is None:
            continue
        features.append(found)
        refusals += lost(found, repo, branch)
        if found.branch is not None:
            reason = unstarted(ws, repo, branch)
            if reason:
                refusals.append((repo, reason))
    return tasks, features, refusals


# (task or repo, why a worktree of it must stay), and feature branch -> those of its folder.
Refusal = tuple[str, Failure | str]
Kept = dict[str, list[Refusal]]
Left = dict[tuple[str, str], str]  # as steps.left_behind gives it


class Work:
    """What epc sync does and what a fetch would bring, as work reads it.

    fetch      repo -> why origin holds commits its primary lacks
    forward    repo -> the upstream a primary fast-forwards to
    stuck      repo -> why a primary cannot fast-forward
    removals   feature branch -> (the task Removals, the feature Removals) of its folder
    kept       feature branch -> why its folder stays, as folder_removals gives
    unread     repo -> why origin went unread
    behind     repo -> why upstream went unread, the primary's copy of it kept
    listed     repo -> the Listed of its worktrees
    folders    branch folder -> why it stays, or None; as feature_folders gives
    """

    def __init__(self) -> None:
        self.fetch, self.forward, self.stuck, self.unread = {}, {}, {}, {}
        self.removals, self.kept, self.listed, self.folders = {}, {}, {}, {}
        self.behind = {}

    def remove(self) -> list[str]:
        """The branches of the folders that stand to be removed."""
        return [branch for branch, (tasks, features) in self.removals.items() if tasks or features]

    def leave(self, ws: layout.Workspace, repos: Container[str | None]) -> set[str]:
        """Drops repos and every branch folder that holds a feature or task worktree of one;
        returns those folders."""
        held = {
            place.folder
            for place in layout.checkouts(ws)
            if place.repo in repos and place.kind in ("feature", "task") and place.folder
        }
        self.listed = {repo: found for repo, found in self.listed.items() if repo not in repos}
        for folders in (self.removals, self.kept, self.folders):
            for folder in held & folders.keys():
                del folders[folder]
        return held


def tips(primary: Path, remote: str, branches: list[str]) -> dict[str, str]:
    """branch -> the remote's tip of each of branches it holds, by git ls-remote."""
    refs = [f"refs/heads/{branch}" for branch in branches]
    out = {}
    for line in ls_remote(primary, remote, *refs).splitlines():
        commit, _, ref = line.partition("\t")
        out[ref.removeprefix("refs/heads/")] = commit
    return out


def fetch_reasons(
    repo: str,
    primary: Path,
    branches: list[str],
    heads: Iterable[tuple[str, str]],
) -> list[str]:
    """Why a fetch into primary is due: each origin's branch among origin's default branch,
    the bases of the repo's local features and heads that holds a commit the primary lacks."""
    wanted = {default_branch("origin", cwd=primary)}
    for branch in branches:
        wanted.add(branch_config(primary, branch, worktree.BASE_KEY))
    wanted |= {branch for named, branch in heads if named == repo}
    held = tips(primary, "origin", sorted(name for name in wanted if name))
    return [
        f"origin's {branch} has {commit[:12]}, a commit the primary lacks"
        for branch, commit in held.items()
        if not has_commit(primary, commit)
    ]


def upstream_reasons(primary: Path) -> list[str]:
    """Why a fetch of upstream is due: its default branch, as its HEAD names it now,
    differs from the primary's copy.
    An upstream whose HEAD names no branch raises Failure, as one that gives no answer does."""
    if config.UPSTREAM not in git("remote", cwd=primary).splitlines():
        return [f"the primary lacks the remote {config.UPSTREAM}"]
    answer = ls_remote(primary, "--symref", config.UPSTREAM, "HEAD")
    branch = symref_target(answer)
    if branch is None:
        raise Failure("its HEAD does not name a branch")
    commit = answer.splitlines()[-1].split()[0]
    # The primary can hold the commit through origin, its copy of upstream's branch behind.
    head, copy = f"refs/remotes/{config.UPSTREAM}/HEAD", f"refs/remotes/{config.UPSTREAM}/{branch}"
    if (
        read_git("symbolic-ref", "-q", head, cwd=primary) == copy
        and read_git("rev-parse", "--verify", "--quiet", copy, cwd=primary) == commit
    ):
        return []
    return [
        f"upstream's default branch {branch} is at {commit[:12]}, and the primary's copy is not"
    ]


def forwarding(primary: Path, default: str | None) -> tuple[str | None, str | None]:
    """(the upstream and what keeps primary from it), one of them None:
    the upstream's name where primary can fast-forward to a commit beyond its HEAD, else why not.
    (None, None) where primary holds its upstream's tip already or is ahead of it,
    and for a work branch tracking none of its name (workspace.work_branch).
    default: origin's default branch."""
    run = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    held = workspace.work_branch(primary, default)
    if held and run.stdout.strip() != f"origin/{held}":
        return None, None
    if default and worktree.is_detached(primary):
        steps = worktree.run_steps(workspace.switch_steps(primary, primary, default))
        return None, f"the primary checkout {primary} is not on a branch; run {steps}"
    if run.returncode != 0:
        return None, (
            f"the primary checkout {primary} does not track a branch; run "
            f"`git -C {shlex.quote(str(primary))} branch --set-upstream-to origin/<default branch>`"
        )
    upstream = run.stdout.strip()
    head, tip = git("rev-parse", "HEAD", cwd=primary), git("rev-parse", "@{upstream}", cwd=primary)
    if head == tip:
        return None, None
    if is_ancestor(primary, head, tip):
        return upstream, None
    if is_ancestor(primary, tip, head):
        return None, None
    return (
        None,
        f"cannot fast-forward {primary} to {upstream}: the branch has commits its upstream lacks",
    )


def work(
    ws: layout.Workspace,
    heads: Iterable[tuple[str, str]] = (),
    fetching: bool = True,
    defaults: dict[str, str | None] | None = None,
    opened: Collection[tuple[str, str]] = (),
) -> Work:
    """What `epc sync` has to do, found without changing anything.
    heads: more (repo, branch) pairs to compare with origin.
    fetching=False skips asking origin.
    defaults: repo -> origin's default branch, where the caller has read it.
    opened: the (repo, branch) of each feature known to have an open PR.
    Removals are judged by the commits already fetched."""
    found = Work()
    primaries = present_primaries(ws)
    found.listed = {repo: worktree.worktrees(primary) for repo, primary in primaries.items()}
    found.folders = feature_folders(ws, found.listed)
    held = [folder for folder, why in found.folders.items() if why is None]
    for repo, primary in primaries.items():
        if fetching and has_origin(primary):
            branches = [branch for branch in held if has_ref(primary, f"refs/heads/{branch}")]
            try:
                reasons = fetch_reasons(repo, primary, branches, heads)
            except Failure as error:
                found.unread[repo] = str(error)
            else:
                if tracking.upstream_of(ws, repo) is not None:
                    try:
                        reasons += upstream_reasons(primary)
                    except Failure as error:
                        found.behind[repo] = str(error)
                if reasons:
                    found.fetch[repo] = "; ".join(reasons)
        if defaults is None:
            default = default_branch("origin", cwd=primary, ask=fetching)
        else:
            default = defaults[repo]
        upstream, stuck = forwarding(primary, default)
        if upstream:
            found.forward[repo] = upstream
        if stuck:
            found.stuck[repo] = stuck
    for branch in held:
        *removals, refusals = folder_removals(ws, branch, found.listed, opened)
        if refusals:
            found.kept[branch] = refusals
        else:
            found.removals[branch] = removals
    return found


def present_primaries(ws: layout.Workspace) -> dict[str, Path]:
    return {
        repo: layout.path(ws, repo)
        for repo in ws.repos
        if (layout.path(ws, repo) / ".git").is_dir()
    }


def commits_of(primary: Path, branch: str, past: str = "", read: str | None = None) -> int | None:
    """The count of branch's commits, those of the branch past aside.
    With read, the commit a review round read, those since it along the first parent,
    so a merge counts as one.
    None where primary lacks branch or read."""
    if not has_ref(primary, f"refs/heads/{branch}"):
        return None
    if read is not None and not has_commit(primary, read):
        return None
    aside = [f"^refs/heads/{past}"] if past else []
    aside += ["--first-parent", f"^{read}"] if read else []
    return int(git("rev-list", "--count", f"refs/heads/{branch}", *aside, cwd=primary))


def task_work(
    primary: Path, place: Path, feature: str, task: str, read: str | None = None
) -> tuple[int | None, bool]:
    """(the commits of task past feature, as commits_of counts them,
    whether its worktree at place holds uncommitted changes)."""
    commits = commits_of(primary, task_branch(feature, task), feature, read)
    return commits, (place / ".git").exists() and bool(uncommitted_lines(place))
