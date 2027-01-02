"""`epc sync`: updates a workspace's checkouts and reports what differs on the host."""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Container
from collections.abc import Generator
from pathlib import Path
from typing import NoReturn

from . import agent
from . import config
from . import environment
from . import epic
from . import harness
from . import history
from . import hooks
from . import items
from . import launcher
from . import layout
from . import lock
from . import provider
from . import steps
from . import style
from . import tracking
from . import work
from . import workspace
from . import worktree
from .clone import fetch_remote
from .clone import name_setups
from .git import Failure
from .git import default_base
from .git import default_branch
from .git import git
from .git import has_origin
from .git import has_ref
from .git import read_git
from .git import task_branch

# The <n> of a folder <ws>/.notes/<repo>-<n> of working files.
WORK_NUMBER = re.compile(r"[1-9][0-9]*")
# <ws>/.notes/.closed/<date> holds the working files moved on that day, for this many days.
CLOSED = ".closed"
CLOSED_DAYS = 30
LOCK = "sync.lock"


@contextlib.contextmanager
def one_at_a_time(root: Path) -> Generator[None]:
    """Holds the workspace's sync lock until the block ends, waiting for another sync.
    Restarts where the wait brought new code.
    Refuses in a command of the sync that holds the lock.
    Holds none where the lock file cannot be opened, and says so."""
    path = root / layout.LOCAL / LOCK
    try:
        path.parent.mkdir(exist_ok=True)
        # The descriptor is not inheritable: no process that outlives the sync keeps the lock.
        opened = open(path, "a+", encoding="utf-8")
    except OSError as error:
        opened = None
        lock.say(
            f"epc sync: cannot open {path}: {error.strerror}; "
            "start no other sync until this one ends"
        )
    if opened is None:
        yield
        return
    with opened as handle:
        if not lock.try_flock(handle, fcntl.LOCK_EX):
            handle.seek(0)
            # A sync that restarted finds its own number until the next holder writes one.
            holder = handle.read().strip()
            if holder != str(os.getpid()) and environment.SYNC.read() == holder != "":
                raise Failure(
                    "`epc sync` runs this command already; take `epc sync` out of the command"
                )
            head = own_head()
            lock.say("epc: waiting for another `epc sync`")
            fcntl.flock(handle, fcntl.LOCK_EX)
            if own_head() != head:
                restart()
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        environment.SYNC.give(str(os.getpid()))
        yield


def refuse_shared(ws: layout.Workspace) -> None:
    line = work.shared_line(ws)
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
        []
        if run.returncode == 0
        else [f"git worktree repair failed in {primary} (exit {run.returncode})"]
    )


def fetch_primary(primary: Path) -> list[str]:
    """The failures of fetching origin into primary; empty where it fetched."""
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure as error:
        return [f"{error}; sync goes by the refs of the last fetch"]
    return []


def forward_primary(primary: Path, repo: str, todo: work.Work) -> list[str]:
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
    if config.UPSTREAM in hooks.remote_urls(primary):
        try:
            history.fetch_upstream(primary)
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
                f"epc: did not sync the fork {fork} with upstream: {host.name} gives no default branch for it; {fix}"
            )
            return failed
        sessions[host.name].sync_fork(fork, branch)
    except provider.HostError as error:
        # The note names a refused write; the exit status stays sync's.
        if error in agent.REFUSED:
            agent.REFUSED.remove(error)
        print(
            f"epc: {host.name} did not sync {branch or 'the default branch'} of the fork {fork} with upstream: "
            f"{error}; {fix}"
        )
    return failed


def remove_folder(
    ws: layout.Workspace, branch: str, todo: work.Work, newer: Container[str]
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
            print(f"epc: kept {folder}: its peer {removal.target} needs a newer epc too")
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
    ws: layout.Workspace, todo: work.Work, elsewhere: set[tuple[str, str]], left: work.Left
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


def move_peers(ws: layout.Workspace, folder: str) -> list[str]:
    failed = []
    for place in layout.checkouts(ws):
        if place.kind != "peer" or place.task is not None or place.folder != folder:
            continue
        assert place.root is not None and place.repo is not None
        primary = layout.path(ws, place.repo)
        if not has_origin(primary):
            continue
        if not worktree.is_detached(place.root):
            print(f"epc: kept the peer {place.root} where it is: it has a branch checked out")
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
    """Clones each listed repo whose checkout is missing; in an agent's session, names them."""
    failed, missing, cloned = [], [], []
    for repo, entry in ws.repos.items():
        primary = layout.path(ws, repo)
        if (primary / ".git").exists():
            continue
        if primary.exists() or primary.is_symlink():
            failed.append(
                f"{primary} already exists and is not a checkout of {repo}; move it elsewhere, then run `epc sync` again"
            )
            continue
        if environment.agent_session():
            missing.append(repo)
            continue
        primary.parent.mkdir(parents=True, exist_ok=True)
        try:
            workspace.checked_clone(config.origin(entry), primary, repo, ws.root)
        except Failure as error:
            failed.append(str(error))
            continue
        cloned.append(repo)
        print(f"epc: cloned {config.origin(entry)} into {primary}")
    name_setups(ws.root, cloned)
    if missing:
        what = "the checkout" if len(missing) == 1 else "the checkouts"
        style.say(
            f"epc: {what} of {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} missing; "
            f"{style.ask('run `epc sync`')}",
            style.NEEDS,
        )
    return failed


def write_harness(ws: layout.Workspace) -> list[str]:
    try:
        harness.write(ws.root)
    except harness.Refused as error:
        return [f"the harness: {refusal}" for refusal in error.refused]
    except (config.ConfigError, layout.LayoutError) as error:
        return [f"the harness: {error}"]
    return []


def local_fixes(ws: layout.Workspace) -> list[str]:
    """The parts of epc sync that change only this machine's files; returns their failures.
    Refuses as shared_line says."""
    refuse_shared(ws)
    failed = []
    for repo in work.present_primaries(ws):
        failed += repair(ws, repo)
    failed += workspace.write_hooks(ws)
    failed += write_harness(ws)
    return failed


def match_remotes(ws: layout.Workspace, repo: str, primary: Path) -> list[str]:
    listed, failed = ws.repos[repo]["remotes"], []
    held = {
        name: fetched[0] for name, (fetched, _) in hooks.remote_urls(primary).items() if fetched
    }
    for name, url in listed.items():
        if name not in held:
            section = f"remote.{name}"
            own = ("config", "--local", "--get-regexp", rf"^{re.escape(section)}\.")
            try:
                # git refuses to add a name that the clone's own config has without a URL.
                if read_git(*own, cwd=primary):
                    if not read_git("config", "--get-all", f"{section}.fetch", cwd=primary):
                        refs = f"+refs/heads/*:refs/remotes/{name}/*"
                        git("config", f"{section}.fetch", refs, cwd=primary)
                    # Last: a run that stops ahead of it leaves the remote for the next one.
                    git("config", f"{section}.url", url, cwd=primary)
                else:
                    git("remote", "add", name, url, cwd=primary)
                print(f"epc: added the remote {name} {url} to {primary}")
                fetch_remote(primary, name)
            except Failure as error:
                failed.append(str(error))
        elif held[name] != url:
            print(
                f"epc: the remote {name} of {primary} is {held[name]}, but the workspace's {layout.CONFIG} "
                f"has {url}; change the wrong one"
            )
    for name in held:
        if name not in listed:
            print(
                f"epc: the remote {name} of {primary} is not in the workspace's {layout.CONFIG}; kept the remote"
            )
    return failed


def unlisted_checkouts(ws: layout.Workspace) -> None:
    for folder in layout.subfolders(ws.root / layout.PRIMARY):
        if folder.name not in ws.repos and (folder / ".git").exists():
            print(
                f"epc: {folder} is a checkout that the workspace's {layout.CONFIG} does not list; "
                "add it under repos, or move it elsewhere"
            )


def reading_of(ws: layout.Workspace, issues: tracking.Issues) -> steps.Reading:
    """The features' state, read with the session and the lists of issues."""
    reading = steps.Reading(ws, "epc sync")
    reading.sessions[issues.session.host.name] = issues.session
    reading.cache |= {("issues", repo.lower()): issues for repo in issues.repos}
    return reading


def left_tasks(reading: steps.Reading, kept: work.Kept) -> tuple[work.Left, list[str]]:
    """(steps.left_behind of the features of kept, the failures)."""
    left: work.Left = {}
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
        done = f"epc: set the base {pull.base} of {pull.reference} again"
        tracking.write_base(session, pull, pull.base, done, again=True)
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
            failed.append(f"cannot delete {day}: {error}; fix that, then run `epc sync` again")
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
            if error.status == provider.TRANSFERRED:
                print(f"epc: {error}; kept {folder}; rename or delete the folder")
            else:
                failed.append(
                    f"cannot read {reference}: {error}; kept {folder}; run `epc sync` again"
                )
            continue
        if item is None or item.state not in ("closed", "merged"):
            continue
        try:
            target = set_aside(folder, notes / CLOSED, datetime.date.today())
        except OSError as error:
            failed.append(f"cannot move {folder}: {error}; fix that, then run `epc sync` again")
            continue
        print(f"epc: moved {folder} to {target}, the working files of {reference}")
    return failed


def host_steps(
    ws: layout.Workspace,
    features: dict[str, list[str]],
    elsewhere: set[tuple[str, str]],
    kept: work.Kept,
    left: work.Left,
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
                ahead, changed = work.task_work(primary, place, feature, task)
            except Failure as error:
                failed.append(f"cannot read {task} in {place}: {error}")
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


def own_head() -> str:
    """The commit of the checkout this code runs from; empty where it runs from none."""
    kit = launcher.KIT
    return git("rev-parse", "HEAD", cwd=kit) if (kit / ".git").exists() else ""


def restart() -> NoReturn:
    """Replaces the process with the checkout's epc, on the same arguments and environment."""
    sys.stdout.flush()
    sys.stderr.flush()
    command = str(launcher.KIT / launcher.COMMAND)
    os.execv(command, [command, *sys.argv[1:]])


def update_own_code(
    ws: layout.Workspace, sessions: dict[str, provider.Session]
) -> dict[str, tuple[list[str], bool]]:
    """Updates the primary checkout this code runs from.
    Where that fast-forwards the checkout, restarts on the new code.
    Returns {repo: what update_primary returned} where the checkout stayed,
    {} where no primary holds the code.
    A refused fast-forward goes unnamed here: the caller's own pass meets the refusal again."""
    for repo, primary in work.present_primaries(ws).items():
        if primary.resolve() != launcher.KIT:
            continue
        failed, fetched = update_primary(ws, repo, primary, sessions)
        upstream = (
            work.forwarding(primary, default_branch("origin", cwd=primary))[0] if fetched else None
        )
        if upstream:
            head = git("rev-parse", "HEAD", cwd=primary)
            fast_forward(primary, upstream)
            # git can exit 0 and leave HEAD, as under branch.<name>.mergeoptions --squash.
            if git("rev-parse", "HEAD", cwd=primary) != head:
                restart()
        return {repo: (failed, fetched)}
    return {}


def sync(cwd: str | Path | None = None) -> int:
    """Syncs the workspace holding cwd; raises Failure with every failure after the rest has run."""
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    with one_at_a_time(root):
        return sync_workspace(root)


def sync_workspace(root: Path) -> int:
    """The work of sync, under its lock. Refuses as shared_line says, first."""
    ws = config.load_workspace(root)
    refuse_shared(ws)
    sessions = {}
    updated = update_own_code(ws, sessions)
    if line := harness.unhooked_line(ws.root):
        style.say(f"epc: {line}", style.NEEDS)
    failed = []
    try:
        failed += clone_missing(ws)
    finally:  # a stopped clone leaves the checkouts ahead of it set up
        failed += workspace.write_hooks(ws)
    primaries = work.present_primaries(ws)
    unlisted_checkouts(ws)
    for repo in primaries:
        failed += repair(ws, repo)
    fetched = []
    for repo, primary in primaries.items():
        found, ran = updated.get(repo) or update_primary(ws, repo, primary, sessions)
        failed += found
        if ran:
            fetched.append(repo)
    defaults = {repo: default_branch("origin", cwd=primary) for repo, primary in primaries.items()}
    todo = work.work(ws, fetching=False, defaults=defaults)
    for repo in fetched:
        failed += forward_primary(primaries[repo], repo, todo)
    for repo, primary in primaries.items():
        several = repo if len(ws.repos) > 1 else None
        line = workspace.work_branch_line(primary, primary, several, defaults[repo])
        if line:
            print(f"epc: {line}")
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
    whole, ws = ws, layout.Workspace(ws.root, entries)
    listed, folders = todo.listed, todo.folders
    features = {
        folder: work.task_names(ws, folder, listed)
        for folder, why in folders.items()
        if why is None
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
    workspace.delete_removed(ws.root)
    behind: work.Left = {}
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
    named = {
        error.recorded
        for refusals in todo.kept.values()
        for _, error in refusals
        if isinstance(error, worktree.Gone)
    }
    for repo, primary in primaries.items():
        for record in layout.missed_worktrees(ws, repo):
            # A kept folder's reason has named its record already.
            if record.recorded not in named:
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
