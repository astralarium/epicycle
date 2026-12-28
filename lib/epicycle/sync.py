"""`epc sync`: updates a workspace's checkouts and reports what differs on the host."""

from __future__ import annotations

import datetime
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Collection
from collections.abc import Container
from collections.abc import Iterable
from collections.abc import Iterator
from functools import partial
from pathlib import Path

from . import agent
from . import config
from . import epic
from . import harness
from . import hooks
from . import items
from . import launcher
from . import layout
from . import provider
from . import tracking
from . import workspace
from . import worktree
from .git import Failure
from .git import branch_config
from .git import default_base
from .git import default_branch
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor
from .git import read_git
from .git import symref_target
from .git import task_branch
from .git import uncommitted_lines

TYPE_CHECKING = False
if TYPE_CHECKING:
    from . import steps

ORIGIN_TIMEOUT = 60
# The <n> of a folder <ws>/.notes/<repo>-<n> of working files.
WORK_NUMBER = re.compile(r"[1-9][0-9]*")
# <ws>/.notes/.closed/<date> holds the working files moved on that day, for this many days.
CLOSED = ".closed"
CLOSED_DAYS = 30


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
                f"{line}; where the worktree moved, run `git -C {shlex.quote(str(primary))} worktree "
                f"repair <its new folder>`, else delete the stale record {record}"
            )
        return f"{line}; for a second workspace run `epc clone <url> --dir <folder>`"
    return None


def refuse_shared(ws: layout.Workspace) -> None:
    line = shared_line(ws)
    if line is not None:
        raise Failure(line)


def repair(ws: layout.Workspace, repo: str) -> list[str]:
    primary = layout.path(ws, repo)
    places = layout.linked_places(ws, repo)
    run = subprocess.run(
        ["git", "worktree", "repair", *map(str, places)],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    for line in (run.stdout + run.stderr).strip().splitlines():
        print(f"epc: git worktree repair in {primary}: {line}")
    return (
        [] if run.returncode == 0 else [f"git worktree repair exited {run.returncode} in {primary}"]
    )


def fetch_primary(primary: Path) -> list[str]:
    """The failures of fetching origin into primary; empty where it fetched."""
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure as error:
        return [f"{error}; the removals run against the local refs"]
    return []


def forward_primary(primary: Path, repo: str, todo: Work) -> list[str]:
    """Fast-forwards primary where todo names its repo; the failures,
    todo's stuck one or git's refusal."""
    if repo in todo.stuck:
        return [todo.stuck[repo]]
    if repo not in todo.forward:
        return []
    return fast_forward(primary, todo.forward[repo])


def fast_forward(primary: Path, upstream: str) -> list[str]:
    """Fast-forwards primary to upstream, printing that; returns git's refusal."""
    try:
        git("merge", "-q", "--ff-only", "@{upstream}", cwd=primary)
    except Failure as error:
        return [f"cannot fast-forward {primary} to {upstream}: {error}"]
    print(f"epc: fast-forwarded {primary} to {upstream}")
    return []


def sync_fork(
    ws: layout.Workspace, repo: str, primary: Path, sessions: dict[str, provider.Session]
) -> list[str]:
    """Fetches upstream, then asks the host serving origin to sync the fork's default branch.
    A refused or failed sync prints one note.
    sessions: host name -> Session, filled as hosts are asked."""
    entry = ws.repos[repo]
    if config.upstream(entry) is None:
        return []
    failed = []
    if config.UPSTREAM in git("remote", cwd=primary).splitlines():
        try:
            worktree.fetch_upstream(primary)
        except Failure as error:
            failed.append(str(error))
    host, fork = provider.provider(config.origin(entry))
    if host is None:
        return failed
    assert fork is not None
    branch, fix = None, f"sync the fork on its page on {host.name}"
    try:
        if host.name not in sessions:
            sessions[host.name] = provider.session_of(host, ws.root)
        branch = sessions[host.name].default_branch(fork)
        if not branch:
            print(
                f"epc: kept the fork {fork} unsynced with upstream: the host names no default branch for the fork; {fix}"
            )
            return failed
        sessions[host.name].sync_fork(fork, branch)
    except provider.HostError as error:
        # The note names a refused write; the exit status stays sync's.
        if str(error) in agent.REFUSED:
            agent.REFUSED.remove(str(error))
        print(
            f"epc: the host left {branch or 'the default branch'} of the fork {fork} unsynced with upstream: "
            f"{agent.answer(error)}; {fix}"
        )
    return failed


def unstarted(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """Why the feature branch, whose commits its base holds, stays; None where it goes."""
    primary = layout.path(ws, repo)
    start = branch_config(primary, branch, worktree.START_KEY)
    if start is None:
        return (
            f"{branch} of {repo} holds no start commit, and its base holds its commits; run "
            f"`epc worktree remove {shlex.quote(branch)}`"
        )
    if (
        has_ref(primary, f"refs/heads/{branch}")
        and git("rev-parse", f"refs/heads/{branch}", cwd=primary) == start
    ):
        return (
            f"{branch} of {repo} sits at its start commit: a fresh feature stays; to drop it, run "
            f"`epc worktree remove {shlex.quote(branch)}`"
        )
    if worktree.has_origin(primary) and branch_config(primary, branch, "remote") is None:
        return (
            f"{branch} of {repo} tracks no branch of origin: a fresh feature stays; run `git push -u origin "
            f"{branch}`, or run `epc worktree remove {branch}`"
        )
    return None


def no_branch(folder: str) -> str:
    return f"the repo of a worktree in it holds no local branch {folder}"


def feature_folders(
    ws: layout.Workspace, listed: dict[str, list[worktree.Listed]]
) -> dict[str, str | None]:
    """Returns {branch folder: why it stays}; None for a folder that is its branch's feature.
    listed: repo -> the Listed of its worktrees."""
    out, others = {}, {}
    for place in layout.checkouts(ws):
        if (
            place.kind != "feature"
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
        out.setdefault(place.folder, None)
        if entry and entry.branch:
            if entry.branch != place.folder:
                others.setdefault(place.folder, []).append(
                    f"{place.root} holds {entry.branch}, of another folder"
                )
        elif not worktree.has_branch(layout.path(ws, place.repo), place.folder):
            out[place.folder] = no_branch(place.folder)
    out.update(
        {
            folder: "; ".join([*reasons, "run `epc convert --dry-run`"])
            for folder, reasons in others.items()
        }
    )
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
        return [(name, layout.gone_line(found.primary, record, remove))] if record else []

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


def remove_folder(
    ws: layout.Workspace, branch: str, todo: Work, newer: Container[str]
) -> tuple[list[str], bool]:
    """Returns (the failures, whether the folder went).
    A folder todo keeps stays.
    newer: the repos already named as needing a newer epc."""
    folder = layout.folder(ws, branch)
    if branch in todo.kept:
        return [], False
    tasks, features = todo.removals[branch]
    for removal in (*tasks, *features):
        refused = config.checkout_too_new(removal.target)
        if refused and removal.repo in newer:
            print(f"epc: kept {folder}: its peer {removal.target} needs the newer epc too")
            return [], False
        if refused:
            return [f"kept {folder}: {refused}"], False
    failed = worktree.remove_all(ws, tasks, "epc sync")
    for removal in tasks:
        worktree.remove_empty(removal.target.parent, ws.root)
    if failed:
        return failed + [f"kept {folder}: a task worktree of {branch} stays"], False
    failed = worktree.remove_all(ws, features, "epc sync")
    worktree.remove_empty(folder, ws.root)
    return failed, True


def print_kept(
    ws: layout.Workspace, todo: Work, elsewhere: set[tuple[str, str]], left: Left
) -> None:
    """Prints why each folder todo keeps stays.
    elsewhere: the (owner/repo, branch) of each feature another orchestrator owns,
    whose tasks only that one finishes or cancels.
    left: as steps.left_behind gives it."""
    for branch, refusals in todo.kept.items():
        said = []
        for name in dict.fromkeys(name for name, _ in refusals):
            task = layout.task(name)
            known = task is not None and task.repo in ws.repos
            away = known and (tracking.served(ws, task.repo)[1], branch) in elsewhere
            errors = [error for held, error in refusals if held == name]
            said.append(worktree.kept_text(errors, "" if away else left.get((branch, name))))
        print(f"epc: kept {layout.folder(ws, branch)}: {'; '.join(said)}")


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


def ls_remote(primary: Path, *args: str) -> str:
    """git ls-remote's stdout: no prompt, and a Failure past ORIGIN_TIMEOUT seconds."""
    args = ("ls-remote", *args)
    try:
        run = subprocess.run(
            ["git", *args],
            cwd=primary,
            capture_output=True,
            text=True,
            env={**config.project_env(), "GIT_TERMINAL_PROMPT": "0"},
            timeout=ORIGIN_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        why = f"no answer in {ORIGIN_TIMEOUT} seconds"
        raise Failure(layout.bare_text(f"git {' '.join(args)}: {why}")) from None
    if run.returncode != 0:
        raise Failure(layout.bare_text(f"git {' '.join(args)}: {run.stderr.strip()}"))
    return run.stdout.strip()


def tips(primary: Path, remote: str, branches: list[str]) -> dict[str, str]:
    """branch -> the remote's tip of each of branches it holds, by git ls-remote."""
    refs = [f"refs/heads/{branch}" for branch in branches]
    out = {}
    for line in ls_remote(primary, remote, *refs).splitlines():
        commit, _, ref = line.partition("\t")
        out[ref.removeprefix("refs/heads/")] = commit
    return out


def origin_default(primary: Path, ask: bool = True) -> str | None:
    """origin's default branch as the hooks read it: origin/HEAD, else, with ask, origin's HEAD."""
    head = read_git("symbolic-ref", "-q", "refs/remotes/origin/HEAD", cwd=primary)
    if head or not ask:
        return head.removeprefix("refs/remotes/origin/") if head else None
    try:
        return symref_target(ls_remote(primary, "--symref", "origin", "HEAD"))
    except Failure:
        return None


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
        f"origin's {branch} holds {commit[:12]}, a commit the primary lacks"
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
        raise Failure("its HEAD names no branch")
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
        return None, f"the primary checkout {primary} is on no branch; run {steps}"
    if run.returncode != 0:
        return None, (
            f"the primary checkout {primary} tracks no branch; run "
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
        f"cannot fast-forward {primary} to {upstream}: the branch holds commits its upstream lacks",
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
    defaults: repo -> origin_default, where the caller has read it.
    opened: the (repo, branch) of each feature known to have an open PR.
    Removals are judged by the commits already fetched."""
    found = Work()
    primaries = present_primaries(ws)
    found.listed = {repo: worktree.worktrees(primary) for repo, primary in primaries.items()}
    found.folders = feature_folders(ws, found.listed)
    held = [folder for folder, why in found.folders.items() if why is None]
    for repo, primary in primaries.items():
        if fetching and worktree.has_origin(primary):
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
            default = origin_default(primary, ask=fetching)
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


def move_peers(ws: layout.Workspace, folder: str) -> list[str]:
    failed = []
    for place in layout.checkouts(ws):
        if place.kind != "peer" or place.task is not None or place.folder != folder:
            continue
        assert place.root is not None and place.repo is not None
        primary = layout.path(ws, place.repo)
        if not worktree.has_origin(primary):
            continue
        try:
            worktree.check_peer(place.root)
        except Failure as error:
            print(f"epc: kept the peer {place.root} where it is: {error}")
            continue
        try:
            default, ref = default_base(primary, place.repo)
            if git("rev-parse", "HEAD", cwd=place.root) != git("rev-parse", ref, cwd=primary):
                git("switch", "-q", "--detach", ref, cwd=place.root)
                print(f"epc: moved the peer {place.root} to origin/{default}")
        except Failure as error:
            failed.append(str(error))
    return failed


def clone_missing(ws: layout.Workspace) -> list[str]:
    failed = []
    for repo, entry in ws.repos.items():
        primary = layout.path(ws, repo)
        if (primary / ".git").exists():
            continue
        if primary.exists() or primary.is_symlink():
            failed.append(
                f"{primary} exists and holds no checkout of {repo}; move it aside, then run `epc sync` again"
            )
            continue
        primary.parent.mkdir(parents=True, exist_ok=True)
        try:
            workspace.checked_clone(config.origin(entry), primary, repo, ws.root)
        except Failure as error:
            failed.append(str(error))
            continue
        print(f"epc: cloned {config.origin(entry)} into {primary}")
        try:
            hooks.write_entries(primary)
            workspace.setup(ws, repo, primary)
        except Failure as error:
            failed.append(str(error))
    return failed


def write_harness(ws: layout.Workspace) -> list[str]:
    try:
        harness.kit_tree(ws)
    except harness.Failure as error:
        print(f"epc: kept the harness: {error}")
        return []
    try:
        harness.write(ws.root)
    except (config.ConfigError, layout.LayoutError) as error:
        return [f"the harness: {error}"]
    return []


def present_primaries(ws: layout.Workspace) -> dict[str, Path]:
    return {
        repo: layout.path(ws, repo)
        for repo in ws.repos
        if (layout.path(ws, repo) / ".git").is_dir()
    }


def local_fixes(ws: layout.Workspace) -> list[str]:
    """The parts of epc sync that change only this machine's files; returns their failures.
    Refuses as shared_line says."""
    refuse_shared(ws)
    failed = []
    for repo in present_primaries(ws):
        failed += repair(ws, repo)
    failed += workspace.write_hooks(ws)
    failed += write_harness(ws)
    return failed


def block_failures(primaries: Iterable[Path]) -> list[str]:
    from . import check

    failed = []
    for primary in primaries:
        if not (primary / layout.CONFIG).is_file():
            continue
        kit = primary if launcher.is_kit(primary) else launcher.KIT
        try:
            problems = check.verification(primary, kit, fix=partial(check.block_fix, primary))
        except config.ConfigError as error:
            failed.append(f"the marked blocks of {primary} went unread: {error}")
            continue
        failed += [f"{primary}/{problem}" for problem in problems]
    return failed


def match_remotes(ws: layout.Workspace, repo: str, primary: Path) -> list[str]:
    listed, failed = ws.repos[repo]["remotes"], []
    held = {
        name: git("remote", "get-url", name, cwd=primary)
        for name in git("remote", cwd=primary).splitlines()
    }
    for name, url in listed.items():
        if name not in held:
            git("remote", "add", name, url, cwd=primary)
            print(f"epc: added the remote {name} {url} to {primary}")
            try:
                git("fetch", "-q", name, cwd=primary)
            except Failure as error:
                failed.append(str(error))
        elif held[name] != url:
            print(
                f"epc: the remote {name} of {primary} names {held[name]}, and the workspace's {layout.CONFIG} "
                f"{url}; kept both: set the one you mean"
            )
    for name in held:
        if name not in listed:
            print(
                f"epc: the remote {name} of {primary} is missing from the workspace's {layout.CONFIG}; kept the remote"
            )
    return failed


def unlisted_checkouts(ws: layout.Workspace) -> None:
    for folder in layout.subfolders(ws.root / layout.PRIMARY):
        if folder.name not in ws.repos and (folder / ".git").exists():
            print(
                f"epc: {folder} is a checkout the workspace's {layout.CONFIG} omits; kept the checkout: list it under "
                "repos, or move it out"
            )


def reading_of(ws: layout.Workspace, issues: tracking.Issues) -> steps.Reading:
    """The features' state, read with the session and the lists of issues."""
    from . import steps

    reading = steps.Reading(ws, "epc sync")
    reading.sessions[issues.session.host.name] = issues.session
    reading.cache |= {("issues", repo.lower()): issues for repo in issues.repos}
    return reading


def left_tasks(reading: steps.Reading, kept: Kept) -> tuple[Left, list[str]]:
    """(steps.left_behind of the features of kept, the failures)."""
    from . import steps

    left: Left = {}
    failed: list[str] = []
    for feature in reading.folders():
        if feature.branch not in kept:
            continue
        try:
            reading.load(feature)
            left |= steps.left_behind(feature, kept, "epc sync")
        except Failure as error:
            failed.append(str(error))
    return left, failed


def set_stale_bases(reading: steps.Reading, session: provider.Session) -> list[str]:
    """Sets the base again of each owned feature's PR whose recorded base is stale,
    so that the host reads the commits merged since.
    A refused write prints one note.
    Returns the failures."""
    from . import steps

    failed = []
    for feature in reading.folders():
        try:
            reading.load(feature)
            stale = feature.base_stale("epc sync")
        except steps.Unread as error:
            failed.append(str(error))
            continue
        except (Failure, items.Failure):
            # check_features names the feature's fault.
            continue
        if not stale:
            continue
        pull = feature.opened_pull
        try:
            session.set_base(pull.repo, pull.number, pull.base)
        except provider.HostError as error:
            # The note names a refused write; the exit status stays sync's.
            if str(error) in agent.REFUSED:
                agent.REFUSED.remove(str(error))
            print(
                f"{pull.reference}: the host left the base {pull.base} stale: "
                f"{agent.answer(error)}; "
                f"run `gh pr edit {pull.number} -R {pull.repo} --base {shlex.quote(pull.base)}`"
            )
            continue
        print(
            f"epc: set the base {pull.base} of {pull.reference} again, "
            "for GitHub to read the commits merged since"
        )
    return list(dict.fromkeys(failed))


def set_aside(folder: Path, closed: Path, today: datetime.date) -> Path:
    """Moves folder to the next free name under closed, and returns its new path."""
    if closed.is_symlink():
        raise OSError(f"{closed} is a link")
    day = closed / today.isoformat()
    day.mkdir(parents=True, exist_ok=True)
    target, k = day / folder.name, 1
    while os.path.lexists(target):
        k += 1
        target = day / f"{folder.name}.{k}"
    folder.rename(target)
    return target


def expired(name: str, today: datetime.date) -> bool:
    """Whether name is a date set_aside writes, CLOSED_DAYS or more before today."""
    try:
        day = datetime.date.fromisoformat(name)
    except ValueError:
        return False
    # fromisoformat also reads forms such as 20260101.
    return day.isoformat() == name and (today - day).days >= CLOSED_DAYS


def delete_closed_folders(ws: layout.Workspace) -> list[str]:
    """Deletes each expired date folder of <ws>/.notes/.closed.
    Returns the failures."""
    notes, failed = ws.root / ".notes", []
    closed, today = notes / CLOSED, datetime.date.today()
    try:
        if notes.is_symlink() or closed.is_symlink() or not closed.is_dir():
            return []
        days = [
            entry
            for entry in sorted(closed.iterdir())
            if expired(entry.name, today) and stat.S_ISDIR(entry.lstat().st_mode)
        ]
    except OSError as error:
        return [f"cannot read {closed}: {error}; make it readable, then run `epc sync` again"]
    for day in days:
        try:
            shutil.rmtree(day)
        except OSError as error:
            failed.append(
                f"cannot delete {day}: {error}; fix what the error names, then run `epc sync` again"
            )
            continue
        print(f"epc: deleted {day}, working files kept for {CLOSED_DAYS} days")
    return failed


def move_work_folders(ws: layout.Workspace, session: provider.Session) -> list[str]:
    """Moves each folder <ws>/.notes/<repo>-<n> of working files
    whose issue or PR <n> of <repo> session's host shows as closed or merged.
    Returns the failures."""
    notes, failed = ws.root / ".notes", []
    if notes.is_symlink():
        return []
    # ws can leave out a repo that the workspace lists.
    names = layout.workspace_repos(ws.root) or {}
    folders = []
    try:
        for entry in sorted(notes.iterdir()) if notes.is_dir() else []:
            repo, _, number = entry.name.rpartition("-")
            # A listed repo's own name, such as app-2 beside app, is no <repo>-<n>.
            if entry.name in names or repo not in ws.repos or not WORK_NUMBER.fullmatch(number):
                continue
            # lstat raises for an unreadable entry, where is_dir can answer False.
            if stat.S_ISDIR(entry.lstat().st_mode):
                folders.append((entry, repo, number))
    except OSError as error:
        return [f"cannot read {notes}: {error}; make it readable, then run `epc sync` again"]
    for folder, repo, number in folders:
        host, own = tracking.served(ws, repo)
        if host is not session.host:
            continue
        reference = f"{own}#{number}"
        try:
            item = session.item(own, int(number))
        except provider.HostError as error:
            failed.append(
                f"{reference} went unread, so {folder} stays: {error}; run `epc sync` again"
            )
            continue
        if item is None or item.state not in ("closed", "merged"):
            continue
        try:
            target = set_aside(folder, notes / CLOSED, datetime.date.today())
        except OSError as error:
            failed.append(
                f"cannot move {folder}: {error}; fix what the error names, then run `epc sync` again"
            )
            continue
        print(
            f"epc: moved {folder} to {target}, the working files of {reference}, which is {item.state}"
        )
    return failed


def host_steps(
    ws: layout.Workspace,
    features: dict[str, list[str]],
    elsewhere: set[tuple[str, str]],
    kept: Kept,
    left: Left,
) -> list[str]:
    """Prints each mismatch of the features, a line opening with its item or branch,
    sets each stale PR base again, corrects the user's assignments
    and moves the working files of closed items.
    `epc:` lines report the work done.
    elsewhere is check_features's, kept Work's; left gets left_tasks's answer.
    A refused token or a rate limit stops the token's further requests and is one failure,
    a limit one for each end."""
    failed = []
    for host in provider.PROVIDERS:
        repos = epic.workspace_repos(ws.root, host)
        if not repos:
            continue
        try:
            session = provider.session_of(host, ws.root)
        except provider.HostError as error:
            print(f"epc: skipped the host steps of {host.name}: {error}")
            continue
        assert session.tokens is not None
        refusals = session.tokens.refusals = {}
        issues = tracking.Issues(session, repos)
        behind, found = left_tasks(reading_of(ws, issues), kept)
        left |= behind
        found += tracking.check_features(ws, issues, features, elsewhere)
        # A new reading: check_features moves bases.
        stale = set_stale_bases(reading_of(ws, issues), session)
        found += [line for line in stale if line not in found]
        sys.stdout.flush()
        found += items.correct_assignees(issues, sys.stdout)
        found += move_work_folders(ws, session)
        # The steps' failures that a refusal caused give way to its line,
        # one for each limit's end, which tokens can share.
        texts = [str(refusal) for refusal in refusals.values()]
        said = {error.note if error.limited else str(error): error for error in refusals.values()}
        failed += [line for line in found if not any(text in line for text in texts)]
        failed += [f"{error}; run `epc sync` again" for error in said.values()]
    return failed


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


def task_lines(ws: layout.Workspace, primaries: dict[str, Path]) -> list[str]:
    """Prints a line per task worktree of the workspace, opening with its task id;
    returns a failure per worktree git cannot read."""
    failed, root = [], ws.root.resolve()
    for repo, primary in primaries.items():
        for entry in worktree.worktrees(primary):
            place = Path(entry.path)
            if root / layout.TASKS not in place.parents or not (place / ".git").exists():
                continue
            laid, feature, folder = layout.laid_out(ws, place.relative_to(root).parts)
            task = layout.folder_task(folder) if folder else None
            # A peer and the merge task are no task of repo.
            if laid != repo or feature is None or task is None or entry.peer:
                continue
            refs = [f"refs/heads/{feature}", f"refs/heads/{task_branch(feature, task)}"]
            if not all(has_ref(primary, ref) for ref in refs):
                continue
            try:
                ahead, changed = task_work(primary, place, feature, task)
            except Failure as error:
                failed.append(f"{task} in {place} went unread: {worktree.one_line(error)}")
                continue
            assert ahead is not None  # refs holds its branch
            state = [
                f"{items.plural(ahead, 'commit')} ahead of {feature}",
                "uncommitted changes" if changed else "no uncommitted changes",
            ]
            view = shlex.join(["epc", "task", "view", task])
            print(f"{task} in progress: {', '.join(state)}; run `{view}`")
    return failed


def update_primary(
    ws: layout.Workspace, repo: str, primary: Path, sessions: dict[str, provider.Session]
) -> tuple[list[str], bool]:
    """Syncs repo's fork, then fetches primary; returns (the failures, whether the fetch ran)."""
    failed = sync_fork(ws, repo, primary, sessions)
    found = fetch_primary(primary)
    return failed + found, not found


def update_own_code(
    ws: layout.Workspace, sessions: dict[str, provider.Session]
) -> dict[str, tuple[list[str], bool]]:
    """Updates the primary checkout this code runs from.
    Where that fast-forwards the checkout, replaces the process with the checkout's epc,
    on the same arguments and environment.
    Returns {repo: what update_primary returned} where the checkout stayed,
    {} where no primary holds the code.
    A refused fast-forward goes unnamed here: the caller's own pass meets the refusal again."""
    for repo, primary in present_primaries(ws).items():
        if primary.resolve() != launcher.KIT:
            continue
        failed, fetched = update_primary(ws, repo, primary, sessions)
        upstream = forwarding(primary, origin_default(primary))[0] if fetched else None
        if upstream:
            head = git("rev-parse", "HEAD", cwd=primary)
            fast_forward(primary, upstream)
            # git can exit 0 and leave HEAD, as under branch.<name>.mergeoptions --squash.
            if git("rev-parse", "HEAD", cwd=primary) != head:
                sys.stdout.flush()
                sys.stderr.flush()
                command = str(launcher.KIT / launcher.COMMAND)
                os.execv(command, [command, *sys.argv[1:]])
        return {repo: (failed, fetched)}
    return {}


def sync(cwd: str | Path | None = None) -> int:
    """Syncs the workspace holding cwd; raises Failure with every failure after the rest has run.
    Refuses as shared_line says, first."""
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    ws = config.load_workspace(root)
    refuse_shared(ws)
    sessions = {}
    updated = update_own_code(ws, sessions)
    failed = clone_missing(ws)
    failed += workspace.write_hooks(ws)
    primaries = present_primaries(ws)
    unlisted_checkouts(ws)
    for repo in primaries:
        failed += repair(ws, repo)
    fetched = []
    for repo, primary in primaries.items():
        found, ran = updated.get(repo) or update_primary(ws, repo, primary, sessions)
        failed += found
        if ran:
            fetched.append(repo)
    defaults = {repo: origin_default(primary) for repo, primary in primaries.items()}
    todo = work(ws, fetching=False, defaults=defaults)
    for repo in fetched:
        failed += forward_primary(primaries[repo], repo, todo)
    for repo, primary in primaries.items():
        several = repo if len(ws.repos) > 1 else None
        steps = workspace.work_branch_line(primary, primary, several, defaults[repo])
        if steps:
            print(f"epc: {steps}")
    failed += write_harness(ws)
    sys.stdout.flush()
    # The steps from here on leave alone a repo that needs a newer epc,
    # and the feature and task folders of its own.
    newer = {
        repo: refused
        for repo, primary in primaries.items()
        if (refused := config.checkout_too_new(primary))
    }
    failed += newer.values()
    # Folders fill_peers skips: those, kept folders and folders whose removal ran, failed or not.
    left = todo.leave(ws, newer)
    primaries = {repo: primary for repo, primary in primaries.items() if repo not in newer}
    entries = {repo: entry for repo, entry in ws.repos.items() if repo not in newer}
    whole, ws = ws, layout.Workspace(ws.root, entries, ws.version)
    failed += block_failures(primaries.values())
    listed, folders = todo.listed, todo.folders
    features = {
        folder: task_names(ws, folder, listed) for folder, why in folders.items() if why is None
    }
    for folder, why in folders.items():
        removed = False
        if why is not None:
            print(f"epc: kept {ws.root / folder}: {why}")
            left.add(folder)
        else:
            found, removed = remove_folder(whole, folder, todo, newer)
            failed += found
            if found or removed:
                left.add(folder)
            if removed:
                features.pop(folder)
                listed = {repo: worktree.worktrees(primary) for repo, primary in primaries.items()}
        if not removed:
            failed += move_peers(ws, folder)
        sys.stdout.flush()
    elsewhere: set[tuple[str, str]] = set()
    failed += delete_closed_folders(ws)
    behind: Left = {}
    failed += host_steps(ws, features, elsewhere, todo.kept, behind)
    print_kept(ws, todo, elsewhere, behind)
    failed += task_lines(ws, primaries)
    sys.stdout.flush()
    # After the removals: a primary lacking its origin uses its local branch this run.
    for repo, primary in primaries.items():
        try:
            failed += match_remotes(ws, repo, primary)
            workspace.set_gh_default(primary)
        except Failure as error:
            failed.append(str(error))
    failed += worktree.fill_peers(ws, list(primaries), left)
    kept = "; ".join(str(error) for refusals in todo.kept.values() for _, error in refusals)
    for repo, primary in primaries.items():
        for record in layout.missed_worktrees(ws, repo):
            # A kept folder's reason has named its record already.
            if f"a worktree at {record.recorded}, " not in kept:
                print(f"epc: {layout.gone_line(primary, record)}")
    sys.stdout.flush()
    for repo, primary in primaries.items():
        try:
            workspace.run_checkout(ws, repo, primary, "prune")
        except (Failure, config.ConfigError) as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0
