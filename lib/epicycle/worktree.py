"""Feature and task worktrees: adding and removing them, and what of a task reached its feature."""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Collection
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from . import body
from . import config
from . import fields
from . import history
from . import launcher
from . import layout
from . import lock
from . import provider
from . import style
from . import tracking
from . import workspace
from .config import BASE_KEY
from .config import START_KEY
from .git import Failure
from .git import WorktreeEntry
from .git import branch_config
from .git import default_base
from .git import default_branch
from .git import git
from .git import has_commit
from .git import has_origin
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import one_line
from .git import prepared
from .git import read_git
from .git import run_git
from .git import shown
from .git import task_branch
from .git import uncommitted_lines
from .git import worktree_entries
from .layout import TASK_FORM
from .layout import folder_task
from .layout import task_folder

# Branch config key of a feature: the --peers choice its folder was made with; unset for every repo.
PEERS_KEY = "epicyclePeers"
NO_PEERS = "none"
# Branch config key of a task: `<commit> <tip>`, the last task commit made
# and the commit of the task's branch that it was built from.
BUILT_KEY = "epicycleBuilt"
MERGE_TASK = "merge"


def is_peer(target: Path) -> bool:
    gitdir = layout.gitdir_of(target)
    return gitdir is not None and layout.is_linked(gitdir) and layout.mark_of(gitdir).peer


def base_of(primary: str | Path, repo: str, ref: str) -> tuple[str, str]:
    """(branch name, revision to create a branch from) for ref in primary:
    a branch name, origin/<name> or upstream/<name>, which keeps its remote in the branch name.
    Origin's default branch starts from origin's ref, since its local copy only fast-forwards.
    Any other branch starts from the local one, unless origin's ref holds it."""
    ref = ref.removeprefix("refs/heads/")
    remotes = ("origin/", f"{config.UPSTREAM}/")
    if (named := ref.removeprefix("refs/remotes/")).startswith(remotes):
        ref = named
        if has_ref(primary, f"refs/remotes/{named}"):
            return named.removeprefix("origin/"), f"refs/remotes/{named}"
    name, local, remote = ref, f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"
    held = [found for found in (local, remote) if has_ref(primary, found)]
    if not held:
        raise tracking.NoBranch(f"the base {ref} is not a branch of {repo}, locally or on origin")
    if len(held) == 1:
        return name, held[0]
    if name == default_branch("origin", cwd=primary) or is_ancestor(primary, local, remote):
        return name, remote
    return name, local


def held_configs(ws: layout.Workspace, branch: str, key: str) -> Iterator[tuple[Path, str]]:
    """(primary, value) for each repo of ws whose primary holds the key."""
    for repo in ws.repos:
        primary = layout.path(ws, repo)
        if (primary / ".git").is_dir():
            value = branch_config(primary, branch, key)
            if value is not None:
                yield primary, value


def held_config(ws: layout.Workspace, branch: str, key: str) -> str | None:
    """None where no repo holds it."""
    return next((value for _, value in held_configs(ws, branch, key)), None)


def on_branch(ws: layout.Workspace, repo: str, branch: str) -> bool:
    return on_target(layout.path(ws, repo), branch, layout.path(ws, repo, branch))


def on_target(primary: Path, branch: str, target: Path) -> bool:
    held = checked_out(primary, branch)
    return (
        held is not None
        and os.path.realpath(held) == os.path.realpath(target)
        and (target / ".git").is_file()
    )


def checked_out(primary: str | Path, branch: str) -> str | None:
    """None where no worktree has it checked out."""
    return next((one.path for one in worktree_entries(primary) if one.branch == branch), None)


def gone_at(ws: layout.Workspace, repo: str, at: str | Path) -> layout.Record | None:
    """Git's record of a worktree of repo at at, where its folder is gone."""
    at = os.path.realpath(at)
    return next(
        (
            record
            for record in layout.gone_worktrees(ws, repo)
            if os.path.realpath(record.recorded) == at
        ),
        None,
    )


def check_gone(ws: layout.Workspace, repo: str, at: str | Path) -> None:
    """Refuses a path where git records a worktree whose folder is gone."""
    record = gone_at(ws, repo, at)
    if record:
        raise Failure(layout.gone_line(layout.path(ws, repo), record))


def clear_stale_peer(ws: layout.Workspace, plan: Plan) -> None:
    """Removes the record of a peer folder deleted by hand at plan's target."""
    record = gone_at(ws, plan.repo, plan.target)
    if record is None or plan.target.exists() or not layout.mark_of(record.admin).peer:
        return
    check_submodules(ws, plan.repo, plan.target)
    if (record.admin / "locked").exists():
        git("worktree", "unlock", str(plan.target), cwd=plan.primary)
    else:
        at = os.path.realpath(plan.target)
        head = next((one.head for one in worktrees(plan.primary) if one.path == at), None)
        check_gone_peer(plan.primary, plan.target, head)
    git("worktree", "remove", str(plan.target), cwd=plan.primary)


class Plan:
    """One worktree to add.

    repo     the repo's name
    primary  primary checkout
    target   the worktree's path
    branch   the branch it checks out; None for a peer
    start    the revision a new branch, or a peer, starts at; None to take the existing branch
    track    the new branch starts at origin's branch of the same name, which its config tracks
    config   branch config key -> value to write
    held     the target is a clean peer the worktree takes over, or an unfinished worktree
    source   a peer's start, or a new branch's start off its base, as printed
    """

    def __init__(
        self,
        repo: str,
        primary: Path,
        target: Path,
        branch: str | None,
        start: str | None = None,
        config: dict[str, str] | None = None,
        source: str | None = None,
        track: bool = False,
    ) -> None:
        self.repo, self.primary, self.target, self.branch = repo, primary, target, branch
        self.start, self.config, self.track = start, config or {}, track
        self.held, self.source = False, source


def current_repo(ws: layout.Workspace, cwd: str | Path) -> str | None:
    """The repo of the checkout holding cwd, else the one repo of ws."""
    return layout.place(ws, cwd).repo or (next(iter(ws.repos)) if len(ws.repos) == 1 else None)


def chosen_repos(ws: layout.Workspace, repos: Iterable[str], cwd: str | Path) -> list[str]:
    """The repos named; none named gives the repo holding cwd, else the one repo of ws."""
    repos = [name.strip() for value in repos for name in value.split(",")]
    if "" in repos:
        raise Failure(
            f"--repo has an empty name in {','.join(repos)}; separate the names with single commas"
        )
    if not repos:
        held = current_repo(ws, cwd)
        if held is None:
            raise Failure(
                f"outside a checkout, give --repo <name>, one of "
                f"{', '.join(ws.repos) or 'none listed'}"
            )
        repos = [held]
    out = []
    for repo in dict.fromkeys(repos):
        if repo not in ws.repos:
            raise Failure(
                f"the workspace has no repo {repo}; it has {', '.join(ws.repos) or 'none'}"
            )
        primary = layout.path(ws, repo)
        if not (primary / ".git").is_dir():
            raise Failure(f"the primary checkout of {repo} is missing at {primary}; run `epc sync`")
        out.append(repo)
    return out


def peer_choice(ws: layout.Workspace, text: str) -> list[str]:
    """The repo names in text, [] for NO_PEERS.
    Refuses a repo ws lacks."""
    if text == NO_PEERS:
        return []
    names = [name for name in text.split(",") if name]
    if not names:
        raise Failure(f"--peers takes <name>,… or {NO_PEERS}")
    unknown = [name for name in names if name not in ws.repos]
    if unknown:
        raise Failure(
            f"the workspace has no repo {', '.join(unknown)}; it has {', '.join(ws.repos)}"
        )
    return names


def peer_repos(ws: layout.Workspace, choice: str | None) -> list[str]:
    """Every repo of ws for a None choice.
    A held choice skips a repo ws no longer lists."""
    if choice is None:
        return list(ws.repos)
    return [] if choice == NO_PEERS else [name for name in choice.split(",") if name in ws.repos]


def feature_peers(ws: layout.Workspace, branch: str, repos: Iterable[str]) -> list[Plan]:
    """A peer of each repo, at origin's default branch after a fetch.
    An unfinished one is held.
    Skips a repo without a primary checkout
    and one where git records branch in a linked worktree outside its folder."""
    out = []
    for repo in repos:
        primary, target = layout.path(ws, repo), layout.path(ws, repo, branch)
        if not (primary / ".git").is_dir():
            continue
        held = is_peer(target) and unfinished(primary, target)
        if not held and not workspace.drop_folder(target):
            continue
        if held_elsewhere(primary, branch, target):
            continue
        git("fetch", "-q", "--prune", "origin", cwd=primary)
        default, ref = default_base(primary, repo)
        out.append(
            Plan(
                repo,
                primary,
                target,
                None,
                start=ref,
                source=f"origin/{default}",
            )
        )
        out[-1].held = held
    return out


def task_peers(ws: layout.Workspace, feature: str, task: str, repos: Iterable[str]) -> list[Plan]:
    out = []
    for repo in repos:
        source, target = layout.path(ws, repo, feature), layout.path(ws, repo, feature, task)
        held = is_peer(target) and unfinished(layout.path(ws, repo), target)
        if not held and not workspace.drop_folder(target):
            continue
        if not (source / ".git").exists():
            continue
        head = git("rev-parse", "HEAD", cwd=source)
        out.append(
            Plan(
                repo,
                layout.path(ws, repo),
                target,
                None,
                start=head,
                source=f"the HEAD of {source}",
            )
        )
        out[-1].held = held
    return out


def check_folder(ws: layout.Workspace, branch: str) -> None:
    """Refuses a feature whose branch takes no folder, or one workspace.folder_clash refuses.
    Where the branch's own worktree is what clashes, the refusal is check_moved's."""
    another = "use another branch name"
    try:
        layout.folder(ws, branch)
    except layout.LayoutError as error:
        raise Failure(f"{error}; {another}")
    folders = [found.folder for found in layout.checkouts(ws) if found.folder is not None]
    found = workspace.folder_clash(ws.root, branch, folders)
    if found:
        for repo in ws.repos:
            at = layout.path(ws, repo, branch)
            held = held_elsewhere(layout.path(ws, repo), branch, at)
            if held and around(held, at):
                check_moved(ws, repo, branch)
        raise Failure(f"the folder of {branch} clashes with {found}; {another}")


def check_branch(branch: str, primary: Path) -> None:
    run = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        cwd=primary,
        capture_output=True,
        env=config.project_env(),
    )
    if run.returncode != 0:
        raise Failure(f"{branch!r} is not a valid branch name")


def existing(ws: layout.Workspace, repo: str, branch: str, target: Path) -> Plan:
    """Refuses a branch that is checked out, but in the unfinished worktree at target."""
    primary = layout.path(ws, repo)
    plan = Plan(repo, primary, target, branch)
    plan.held = on_target(primary, branch, target) and unfinished(primary, target)
    held = checked_out(primary, branch)
    if held and not plan.held:
        check_gone(ws, repo, held)
        steps = None
        if workspace.same_path(held, primary):
            several = repo if len(ws.repos) > 1 else None
            default = default_branch("origin", cwd=primary)
            steps = workspace.work_branch_line(primary, primary, several, default)
        raise Failure(steps or f"{branch} of {repo} is checked out in {held}")
    if not held and target.is_dir():
        at = os.path.realpath(target)
        for one in worktree_entries(primary):
            if one.branch and workspace.same_path(one.path, at):
                raise Failure(switched(primary, target, one.branch, branch))
    return plan


def origin_holds(primary: Path, branch: str) -> bool:
    """Whether origin's branch holds every commit of the local one."""
    local, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    return has_ref(primary, remote) and is_ancestor(primary, local, remote)


def add_steps(ws: layout.Workspace, repo: str, branch: str, args: str) -> list[str]:
    """The commands that run `epc feature start <args>`, of repo's branch, on a local branch:
    start alone where it takes the branch,
    else the take where origin's branch holds its commits,
    else start after recording the branch's start commit."""
    primary = layout.path(ws, repo)
    start_it = f"epc feature start {args}"
    local = f"refs/heads/{branch}"
    if (
        not has_ref(primary, local)
        or branch_config(primary, branch, START_KEY) is not None
        or checked_out(primary, branch) is not None
    ):
        return [start_it]
    if origin_holds(primary, branch):
        return [f"epc feature take {args}"]
    start = workspace.start_commit(primary, local, target_branch(primary, repo)[1])
    return [workspace.start_command(primary, branch, start), start_it]


def run_steps(commands: Sequence[str]) -> str:
    return ", then ".join(f"`{command}`" for command in commands)


def task_plan(ws: layout.Workspace, repo: str, feature: str, task: str) -> Plan:
    primary = layout.path(ws, repo)
    branch = task_branch(feature, task)
    check_branch(branch, primary)
    target = layout.path(ws, repo, feature, task)
    if has_ref(primary, f"refs/heads/{branch}"):
        return existing(ws, repo, branch, target)
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(
            f"{repo} has no branch {feature}; run "
            f"`epc feature start {shlex.quote(feature)} --repo {repo}`"
        )
    return Plan(repo, primary, target, branch, start=f"refs/heads/{feature}")


def relock(target: Path, reason: str) -> None:
    """Replaces git's lock on target in one step, where unlock and lock would leave a gap."""
    admin = layout.gitdir_of(target)
    assert admin is not None
    (admin / "locked.new").write_text(reason, encoding="utf-8")
    os.replace(admin / "locked.new", admin / "locked")
    layout.save_mark(admin, None)


def user_locked(target: Path) -> bool:
    """Whether git holds the worktree at target locked, and not by epc."""
    admin = layout.gitdir_of(target)
    assert admin is not None
    return layout.Record(admin, target, target).user_locked


def adding(target: Path) -> str | None:
    """Names the live process, other than this one, that is still adding the worktree at target;
    None for no such process."""
    admin = layout.gitdir_of(target)
    held = layout.mark_of(admin) if admin is not None else layout.Mark()
    if held.pid is None or held.pid == os.getpid() or not held.start:
        return None
    seen = lock.started(held.pid)
    if not seen or seen != held.start and lock.UNREAD not in (seen, held.start):
        return None
    return f"process {held.pid} is adding {target}"


def unwritten_fix(primary: Path, target: Path) -> str | None:
    """The way out for a linked worktree whose files git has not all written: the index comes last.
    None for one it has written."""
    admin = layout.gitdir_of(target)
    assert admin is not None
    if (admin / "index").exists():
        return None
    remove = f"git -C {shlex.quote(str(primary))} worktree remove -f -f {shlex.quote(str(target))}"
    return (
        f"once no git process runs there, ask the user to run `{remove}`, which deletes its files"
    )


def unfinished(primary: Path, target: Path) -> bool:
    """Whether target is a worktree a stopped run left for the next one to finish.
    Refuses one whose run is alive, and one whose files git has not all written."""
    busy = adding(target)
    if busy is not None:
        raise Failure(f"{busy}; once it ends, run the command again")
    admin = layout.gitdir_of(target)
    if admin is None or not layout.mark_of(admin).unfinished:
        return False
    removal = unwritten_fix(primary, target)
    if removal:
        raise Failure(
            f"git did not finish writing the files of {target}; {removal}, "
            "then run the command again"
        )
    return True


def create(plan: Plan) -> None:
    """Adds plan's worktree, or takes the peer or unfinished worktree at its target,
    locked as unfinished; a lock of the user's stays in its place.
    The branch's config comes first: a rerun takes an existing branch as it is.
    It holds what --track would write inside git's longer command,
    which leaves the branch half made where another process holds the config's lock."""
    for key, value in plan.config.items():
        git("config", f"branch.{plan.branch}.{key}", value, cwd=plan.primary)
    peer = plan.branch is None or plan.held and is_peer(plan.target)
    pid = os.getpid()
    start = lock.started(pid)
    reason = layout.unfinished_reason(peer, pid, start)
    branch = []
    if plan.branch is not None and plan.start is not None:
        branch = [plan.branch, plan.start]
    if plan.held:
        held_by_user = user_locked(plan.target)
        if not held_by_user:
            relock(plan.target, reason)
        if plan.branch is not None and peer:
            made = ["--no-track", "-c", *branch] if branch else [plan.branch]
            git("switch", "-q", *made, cwd=plan.target)
            # A peer's mark until the branch is there.
            if not held_by_user:
                relock(plan.target, layout.unfinished_reason(False, pid, start))
        return
    add = ["worktree", "add", "-q", "--lock", "--reason", reason]
    if plan.branch is None:
        assert plan.start
        git(*add, "--detach", str(plan.target), plan.start, cwd=plan.primary)
    elif branch:
        name, start = branch
        git(*add, "--no-track", "-b", name, str(plan.target), start, cwd=plan.primary)
    else:
        git(*add, str(plan.target), plan.branch, cwd=plan.primary)


def removal_lines(checkout: Path) -> tuple[str, ...]:
    """The uncommitted changes that stop a removal or go with it.
    A file that is only missing from disk is none: a killed removal leaves such files."""
    return tuple(line for line in uncommitted_lines(checkout) if not line.startswith(" D "))


def check_peer(target: Path, removing: bool = False) -> None:
    """Refuses a peer a live run is adding,
    or one holding uncommitted changes or commits no branch holds.
    removing: the changes are those of removal_lines."""
    busy = adding(target)
    if busy is not None:
        raise Failure(f"{busy}; once it ends, run the command again")
    lines = removal_lines(target) if removing else uncommitted_lines(target)
    if lines:
        raise uncommitted(target, "peer", lines)
    if holds_no_branch(target, "HEAD"):
        raise Failure(
            f"the peer {target} has commits that are on no branch; run "
            f"`git -C {shlex.quote(str(target))} branch <name>`"
        )


def check_gone_peer(primary: Path, target: Path, head: str | None) -> None:
    """Refuses to drop git's record of a peer that a removal unlocked, its folder gone since,
    while only that record holds commits."""
    if head and holds_no_branch(primary, head):
        raise Failure(
            f"the folder of the peer {target} is gone, and it has commits that are on no branch; "
            f"run `git -C {shlex.quote(str(primary))} branch <name> {head[:12]}`"
        )


def missing_files(checkout: Path) -> list[str]:
    """The files that removal_lines leaves out."""
    args = ("status", "--porcelain", "-z", "--untracked-files=no")
    run = run_git(args, checkout)
    if run.returncode != 0:
        raise Failure(f"git {' '.join(args)}: {one_line(run.stderr)}")
    paths, entries = [], iter(run.stdout.split("\0"))
    for entry in entries:
        if "R" in entry[:2] or "C" in entry[:2]:
            next(entries)  # the path it had before
        elif entry.startswith(" D "):
            paths.append(entry[3:])
    return paths


def restore_missing(checkout: Path, name: str | None = None) -> None:
    """Writes the missing files back from the index, or those called name alone.
    Overwrites no file."""
    paths = [path for path in missing_files(checkout) if name in (None, path.rpartition("/")[2])]
    for start in range(0, len(paths), 500):
        run_git(["checkout-index", "-q", "--", *paths[start : start + 500]], checkout)


def holds_no_branch(checkout: Path, rev: str) -> bool:
    """Whether rev has commits that are on no local or remote branch."""
    return git("rev-list", "-1", rev, "--not", "--branches", "--remotes", cwd=checkout) != ""


def take_peer(plan: Plan) -> None:
    check_peer(plan.target)
    plan.held = True


def check_choice(
    ws: layout.Workspace, branch: str, chosen: Collection[str], choice: str | None
) -> None:
    """Refuses a --peers choice that differs from the one a feature worktree of branch holds
    in a repo outside chosen.
    An unset choice reads as the default."""
    for repo in ws.repos:
        target = layout.path(ws, repo, branch)
        if repo in chosen or not (target / ".git").exists() or is_peer(target):
            continue
        held = branch_config(layout.path(ws, repo), branch, PEERS_KEY)
        if held != choice:
            used = f"--peers {held}" if held else "the default peers, every repo"
            raise Failure(f"{branch} of {repo} already uses {used}")


def add_all(
    ws: layout.Workspace, plans: Sequence[Plan], again: str, base: str | None = None
) -> list[str]:
    """Creates each worktree and runs its setup, warning of a checkout that holds no check.
    again: the command to run again after a failed setup.
    base: the start of a new branch whose config holds none.
    A failing setup keeps its worktree, unfinished; a failed creation stops.
    Either leaves the worktrees on a branch unfinished too:
    a rerun, which passes over a finished one, then reaches them and the peers.
    A merge's worktree stays unfinished until merge_base_steps has merged.
    Returns the failures."""
    failed = []
    for plan in plans:
        taken = plan.branch is not None and is_peer(plan.target)
        try:
            create(plan)
        except Failure as error:
            remove_empty(plan.target, ws.root)
            failed.append(str(error))
            break
        if plan.branch is None:
            print(f"epc: added the peer {plan.target} at {plan.source}")
        else:
            how = (
                f"{plan.branch} from origin/{plan.branch}"
                if plan.track
                else f"the new branch {plan.branch} from {plan.source or plan.config.get(BASE_KEY, base)}"
                if plan.start
                else plan.branch
            )
            print(f"epc: {'put the peer' if taken else 'added'} {plan.target} on {how}")
        sys.stdout.flush()
        try:
            commands = workspace.setup(ws, plan.repo, plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix the failure, then run `{again}` again")
        else:
            if plan.branch is None:
                relock(plan.target, layout.PEER_LOCK)
            elif not commands.holds_check:
                config.warn_no_check("epc", plan.repo, plan.target)
    if not failed:
        for plan in plans:
            if plan.branch in (None, task_branch(base or "", MERGE_TASK)):
                continue
            if not user_locked(plan.target):
                git("worktree", "unlock", str(plan.target), cwd=plan.primary)
    return failed


def item_of(text: str) -> tuple[provider.GitHub | None, str | None, int] | None:
    """(host or None, owner/repo or None, number) of the item text names; None for a branch name."""
    try:
        return provider.parse_name(text)
    except ValueError:
        return None


def folder_origin(name: str, cwd: str | Path, tail: str = "") -> str:
    """The <owner>/<repo> of the origin of the repo in folder name, in the workspace holding cwd.
    tail: what follows the name in the text typed, such as #<n>, for the form a refusal names."""
    write = f"write <owner>/<repo>{tail}"
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(f"{name}{tail} needs a workspace to name its repo; {write}")
    ws = config.load_workspace(root)
    if name not in ws.repos:
        raise Failure(
            f"the workspace has no repo {name}; it has {', '.join(ws.repos) or 'none'}; {write}"
        )
    host, own = tracking.served(ws, name)
    if host is None:
        raise Failure(f"the origin of {name} is not on GitHub; {write}")
    return own


def item_repo(
    ws: layout.Workspace,
    text: str,
    named: tuple[provider.GitHub | None, str | None, int],
    repos: list[str],
    cwd: str | Path,
) -> str:
    """Refuses what chosen_repos refuses, several repos, and repos naming another repo."""
    host, own, number = named
    origins = {name: tracking.served(ws, name) for name in ws.repos}
    given = chosen_repos(ws, repos, cwd) if repos else []
    if len(given) > 1:
        raise Failure(f"pass one repo to --repo, not {','.join(given)}")
    here = layout.place(ws, cwd).repo
    if own is not None:
        held = [
            name
            for name, (served, served_own) in origins.items()
            if served is not None and host in (None, served) and served_own.lower() == own.lower()
        ]
        if not held:
            listed = (
                ", ".join(served_own or name for name, (_, served_own) in origins.items()) or "none"
            )
            raise Failure(
                f"the workspace has no repo whose origin is {own}; it has {listed}; run "
                "`epc repo add <url>`"
            )
        repo = held[0]
    else:
        repo = here or (given[0] if given else chosen_repos(ws, [], cwd)[0])
    if given and given[0] != repo:
        named_by = (
            f"{text} names an issue of {repo}"
            if own is not None
            else f"{text} names {origins[repo][1] or repo}#{number} of this checkout's repo {repo}"
        )
        raise Failure(
            f"{named_by}, and --repo names {given[0]}; leave `--repo` out, "
            f"or name an issue of {given[0]}"
        )
    return chosen_repos(ws, [repo], cwd)[0]


def check_places(ws: layout.Workspace, plans: list[Plan], peer_plans: list[Plan]) -> None:
    taken = [
        str(plan.target)
        for plan in plans
        if not plan.held and not workspace.drop_folder(plan.target)
    ]
    if taken:
        raise Failure(f"{', '.join(taken)} already exist{'s' if len(taken) == 1 else ''}")
    for plan in plans + peer_plans:
        if not plan.held:
            check_gone(ws, plan.repo, plan.target)


def add_task(ws: layout.Workspace, repo: str, feature: str, task: str, again: str) -> list[str]:
    """again: as for add_all.
    A finished task worktree already on its branch stays.
    Refuses a task worktree whose folder is gone.
    Git's record of a peer whose folder is gone goes first.
    Returns the failures."""
    primary, target = layout.path(ws, repo), layout.path(ws, repo, feature, task)
    check_gone(ws, repo, target)
    started = not unfinished(primary, target) and on_target(
        primary, task_branch(feature, task), target
    )
    plans = [] if started else [task_plan(ws, repo, feature, task)]
    peer_plans = task_peers(ws, feature, task, [other for other in ws.repos if other != repo])
    for plan in peer_plans:
        clear_stale_peer(ws, plan)
    check_places(ws, plans, peer_plans)
    if started:
        print(f"epc: {target} is already on {task_branch(feature, task)}")
    return add_all(ws, plans + peer_plans, again, feature)


def held_elsewhere(primary: Path, branch: str, at: Path) -> str | None:
    """The linked worktree, outside at, where git records branch; None where there is none."""
    held = checked_out(primary, branch)
    if held is None or os.path.realpath(held) in map(os.path.realpath, (primary, at)):
        return None
    return held


def switch_by_user(at: str | Path, branch: str) -> str:
    return f"ask the user to run `git -C {shlex.quote(str(at))} switch {shlex.quote(branch)}`"


def switched(primary: Path, at: str | Path, held: str, branch: str) -> str:
    """The folder at has held checked out in place of branch."""
    fact = f"{at} has {held} checked out in place of {branch}"
    if not Path(at).is_dir() or not has_branch(primary, branch):
        return fact
    step = switch_by_user(at, branch)
    other = checked_out(primary, branch)
    first = f"{other} has {branch}: switch it to another branch first, then " if other else ""
    return f"{fact}; {first}{step}"


def move_commands(primary: Path, held: str | Path, at: Path) -> list[str]:
    """The commands that move the linked worktree of primary at held to at, which is free
    once held has moved: git moves no folder into itself, so one around at first makes way."""
    move, steps = f"git -C {shlex.quote(str(primary))} worktree move", []
    if around(held, at):
        beside = (Path(f"{held}-{number}") for number in itertools.count(1))
        parked = next(path for path in beside if not os.path.lexists(path))
        steps.append(f"{move} {shlex.quote(str(held))} {shlex.quote(str(parked))}")
        held = parked
    return [
        *steps,
        f"mkdir -p {shlex.quote(str(at.parent))}",
        f"{move} {shlex.quote(str(held))} {shlex.quote(str(at))}",
    ]


def around(folder: str | Path, at: Path) -> bool:
    return any(workspace.same_path(folder, parent) for parent in at.parents)


def immovable(admin: Path, held: str | Path, at: Path, trees: Iterable[Path]) -> str | None:
    """Why the linked worktree at held, whose git dir is admin, cannot move to at, else None.
    A lock is no reason here: git's own refusal names the way on.
    trees: the linked worktrees of all repos. git moves one with another inside it,
    or into another, and loses the inner one with the next move."""
    if (admin / "modules").is_dir():
        return "it has submodules"
    for tree in trees:
        if around(held, tree):
            return f"the worktree {tree} is inside it"
        if around(tree, at) and not workspace.same_path(tree, held):
            return f"the worktree {tree} is in the way of {at}"
    return None


def check_moved(ws: layout.Workspace, repo: str, feature: str) -> None:
    """Refuses a feature git records in a linked worktree outside its folder,
    naming the commands for that worktree."""
    at = layout.path(ws, repo, feature)
    held = held_elsewhere(layout.path(ws, repo), feature, at)
    if not held:
        return
    check_gone(ws, repo, held)
    real, root = Path(os.path.realpath(held)), Path(os.path.realpath(ws.root))
    parts = real.relative_to(root).parts if root in real.parents else ()
    laid, folder, task = layout.laid_out(ws, parts)
    if laid == repo and folder is not None and task is not None:
        back = task_branch(folder, task)
        raise Failure(switched(layout.path(ws, repo), held, feature, back))
    has = f"{feature} of {repo} has its worktree at {held}, not {at}"
    admin = layout.gitdir_of(real)
    trees = [r.path for name in ws.repos for r in layout.records(ws, name) if not r.gone]
    why = immovable(admin, held, at, trees) if admin else None
    if why:
        raise Failure(f"{has}, and it stays there: {why}")
    moves = run_steps(move_commands(layout.path(ws, repo), held, at))
    free = os.path.lexists(at) and not around(held, at)
    raise Failure(f"{has}; {f'move {at} away, then ' if free else ''}run {moves}")


def check_feature_folder(ws: layout.Workspace, repo: str, feature: str, args: str) -> None:
    """Refuses a feature worktree that is missing, detached or on another branch.
    A feature in another linked worktree is refused as by check_moved;
    where no worktree has the feature checked out,
    the refusal names `epc feature start <args>` (add_steps)."""
    at = layout.path(ws, repo, feature)
    if not (at / ".git").exists():
        check_moved(ws, repo, feature)
    if not (at / ".git").exists() or is_peer(at):
        steps = add_steps(ws, repo, feature, args)
        word = "" if steps == [f"epc feature start {args}"] else "if the user asks, "
        raise Failure(
            f"{feature} of {repo} has no feature worktree at {at}; {word}run {run_steps(steps)}"
        )
    switch = switch_by_user(at, feature)
    if is_detached(at):
        raise Failure(f"the feature worktree {at} is detached; {switch}")
    held = git("branch", "--show-current", cwd=at)
    if held != feature:
        raise Failure(switched(layout.path(ws, repo), at, held, feature))


def has_branch(primary: str | Path, branch: str) -> bool:
    """Whether the repo of primary lists the local branch; case counts on any disk."""
    listed = git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=primary)
    return branch in listed.splitlines()


def fill_peers(ws: layout.Workspace, repos: Iterable[str], skip: Collection[str] = ()) -> list[str]:
    """Gives each feature folder of ws made with the default peers
    a peer of each repo in repos it lacks,
    and each of its task folders one at the feature folder's HEAD for that repo.
    A failing setup keeps its peer.
    A place where git records a gone worktree stays empty.
    skip: branch folders left as they are, task folders included.
    A branch folder where another process is adding a worktree is left too, reported.
    Returns the failures."""
    folders, busy = {}, {}
    for found in layout.checkouts(ws):
        if found.folder is None or found.folder in skip:
            continue
        line = adding(found.root) if found.root is not None else None
        if line is not None:
            busy.setdefault(found.folder, line)
        if found.kind in ("feature", "task") and folders.get((found.folder, found.task)) is None:
            assert found.repo is not None
            folders[(found.folder, found.task)] = has_branch(
                layout.path(ws, found.repo), found.folder
            )
    for folder, line in busy.items():
        print(f"epc: kept {ws.root / folder} as it is: {line}")
    failed = []
    for (folder, task), held in sorted(folders.items(), key=lambda item: item[0][1] is not None):
        if folder in busy:
            continue
        if not held:
            print(f"epc: kept {ws.root / folder} as it is: the repo has no local branch {folder}")
            continue
        if held_config(ws, folder, PEERS_KEY) is not None:
            continue
        try:
            plans = (
                task_peers(ws, folder, task, repos)
                if task is not None
                else feature_peers(ws, folder, repos)
            )
            for plan in plans:
                clear_stale_peer(ws, plan)
        except Failure as error:
            failed.append(str(error))
            continue
        plans = [plan for plan in plans if not gone_at(ws, plan.repo, plan.target)]
        failed += add_all(ws, plans, "epc sync")
    return failed


def add_peers(root: str | Path, repo: str) -> int:
    failed = fill_peers(config.load_workspace(root), [repo])
    if failed:
        raise Failure("; ".join(failed))
    return 0


class Listed:
    """A worktree of a repo, a folder deleted by hand included.

    path    real path
    branch  branch; None where detached
    head    HEAD commit
    locked  whether git holds it locked
    peer    whether its mark is a peer's
    kit     whether its mark is epc's: a peer's or an unfinished worktree's
    reason  the lock's reason
    """

    def __init__(self, entry: WorktreeEntry, kept: str | None = None) -> None:
        """kept: the reason saved for it, as layout.kept_marks gives it."""
        self.path = os.path.realpath(entry.path)
        self.branch, self.head = entry.branch, entry.head
        self.locked, self.reason = entry.lock is not None, entry.lock or ""
        held = layout.read_mark(entry.lock, entry.branch, kept)
        self.peer, self.kit = held.peer, held.peer or held.unfinished


def worktrees(primary: str | Path) -> list[Listed]:
    kept = layout.kept_marks(primary)
    return [
        Listed(entry, kept.get(os.path.realpath(entry.path))) for entry in worktree_entries(primary)
    ]


def all_worktrees(ws: layout.Workspace) -> dict[str, list[Listed]]:
    """repo -> the Listed of each of its worktrees, for each repo with a primary checkout."""
    primaries = {repo: layout.path(ws, repo) for repo in ws.repos}
    return {
        repo: worktrees(primary)
        for repo, primary in primaries.items()
        if (primary / ".git").is_dir()
    }


class Kept(Failure):
    """Why a worktree or branch stays, apart from its fix, which ends with the feature.
    heads: the commits that hold the work a finished task gained since."""

    def __init__(self, reason: str, fix: str, heads: Sequence[str] = ()) -> None:
        super().__init__(f"{reason}; {fix}")
        self.reason, self.heads = reason, heads


class Gone(Failure):
    """The refusal of a worktree whose folder is gone, which git records at recorded."""

    def __init__(self, primary: Path, record: layout.Record, remove: str) -> None:
        super().__init__(layout.gone_line(primary, record, remove))
        self.recorded = record.recorded


class Refusals(Failure):
    def __init__(self, errors: Sequence[Failure | str]) -> None:
        super().__init__("; ".join(map(str, errors)))
        self.errors = errors


def kept_text(errors: Sequence[Failure | str], merged: str | None) -> str:
    """merged: the merged_text of what errors keep, which takes the place of each Kept's fix;
    empty leaves the fixes out, None keeps them."""
    plain = merged is None
    said = [str(one) if plain or not isinstance(one, Kept) else one.reason for one in errors]
    return "; ".join([*said, merged] if merged else said)


class Removal(NamedTuple):
    """One worktree to remove, with the commits and files its judgement read.

    repo     the repo's name
    primary  primary checkout
    target   the worktree's path
    branch   the branch it goes with; None for a peer
    head     the worktree's HEAD commit; None where only branch is left
    tip      the commit of branch; None where the repo lacks it
    status   its uncommitted changes that go with it, as uncommitted_lines gives them
    peer     whether it is a peer
    force    whether git removes it with --force for those changes
    closed   the PR of branch closed unmerged, whose unmerged commits go with it; None
    """

    repo: str
    primary: Path
    target: Path
    branch: str | None
    head: str | None
    tip: str | None = None
    status: tuple[str, ...] = ()
    peer: bool = False
    force: bool = False
    closed: provider.Details | None = None


# (folder, its task or None, the Removal of each worktree in it) for each folder,
# and the commit of each branch to delete that no Removal takes.
Ending = tuple[list[tuple[Path, str | None, list[Removal]]], dict[str, str]]


def tip_of(primary: Path, branch: str) -> str | None:
    """None where primary lacks branch."""
    return read_git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=primary)


def target_branch(primary: Path, repo: str) -> tuple[str, str, str]:
    """(the branch a feature merges into, its ref, its label): origin's default branch;
    in a repo without an origin, the branch the primary checkout holds."""
    if has_origin(primary):
        default, ref = default_base(primary, repo)
        return default, ref, f"origin/{default}"
    branch = git("branch", "--show-current", cwd=primary)
    if not branch:
        raise Failure(
            f"the primary checkout {primary} of {repo} is on no branch, and {repo} has no origin"
        )
    return branch, f"refs/heads/{branch}", branch


def holding_refs(
    primary: Path, repo: str, feature: str, task: str | None, remote_base: bool = False
) -> tuple[list[str], str]:
    """(the refs holding the commits of a finished worktree, how to name them):
    for a task its feature branch; for a feature the branch it merges into and its base,
    where an unset base reads as the default branch.
    remote_base: the base only as held on origin, in a repo with an origin."""
    if task is not None:
        if not has_ref(primary, f"refs/heads/{feature}"):
            raise Failure(f"{repo} has no branch {feature}, the feature of task {task}")
        return [f"refs/heads/{feature}"], feature
    default, ref, label = target_branch(primary, repo)
    base = branch_config(primary, feature, BASE_KEY) or default
    kinds = (
        ("remotes/origin",)
        if remote_base and ref.startswith("refs/remotes/")
        else ("heads", "remotes/origin")
    )
    refs = [ref] + [
        found for found in (f"refs/{kind}/{base}" for kind in kinds) if has_ref(primary, found)
    ]
    return refs, label if base == default else f"{label} or its base {base}"


def checked_out_submodules(target: Path) -> list[str]:
    out = []
    for line in git("ls-files", "--stage", "-z", cwd=target).split("\0"):
        mode, _, rest = line.partition(" ")
        path = rest.partition("\t")[2]
        if mode == "160000" and (target / path / ".git").exists():
            out.append(path)
    return out


def checked_out_repos(checkout: Path) -> Iterator[Path]:
    """The git dir of each repo checked out at a gitlink of checkout, nested ones included."""
    for path in dict.fromkeys(checked_out_submodules(checkout)):
        gitdir = layout.gitdir_of(checkout / path)
        if gitdir is not None:
            yield gitdir.resolve()
        yield from checked_out_repos(checkout / path)


def holds_alone(gitdir: Path, rev: str = "--all") -> bool:
    """Whether rev of a submodule's repo reaches a commit past its remotes, its tags
    and its last fetch, which may have named a commit on no branch."""
    # The repo's config may name a checkout that is gone.
    at = (f"--git-dir={gitdir}", f"--work-tree={gitdir}")
    past = ("--not", "--remotes", "--tags", "FETCH_HEAD")
    return git(*at, "rev-list", "-n1", "--ignore-missing", rev, *past, cwd=gitdir) != ""


def submodules_alone(ws: layout.Workspace, repo: str, target: Path) -> tuple[list[str], bool]:
    """(a refusal for each submodule's repo that goes with the worktree at target
    and holds commits of its own, whether git removes the worktree only by --force).
    git's record of a worktree whose folder is gone still keeps such repos."""
    primary = layout.path(ws, repo)
    if target.is_dir():
        admin, checked_out = layout.gitdir_of(target), checked_out_repos(target)
    else:
        record = gone_at(ws, repo, target)
        admin, checked_out = record.admin if record else None, iter(())
    if admin is None:
        return [], False
    repos = dict.fromkeys(
        [*(found.resolve() for found in layout.submodule_repos(admin)), *checked_out]
    )
    drop = f"git -C {shlex.quote(str(primary))} worktree remove -f -f {shlex.quote(str(target))}"
    said = [
        f"a submodule of {target} has commits or a stash that are on none of its remotes, stored "
        f"in {found}; push them, or ask the user to run `{drop}`, which drops them with the folder"
        for found in repos
        if holds_alone(found)
    ]
    return said, bool(repos) or (admin / "modules").is_dir()


def check_submodules(ws: layout.Workspace, repo: str, target: Path) -> None:
    said = submodules_alone(ws, repo, target)[0]
    if said:
        raise Failure("; ".join(said))


def check_whole(target: Path) -> None:
    """Refuses the folder of a worktree whose removal was killed once its .git was gone."""
    if target.is_dir() and not (target / ".git").exists():
        raise Failure(f"{target} has no .git, but git records a worktree there; move or delete it")


def repair_gitfile(ws: layout.Workspace, repo: str, target: Path) -> None:
    """Has git write the .git file that a killed removal deleted from the worktree at target."""
    if target.is_dir() and not os.path.lexists(target / ".git") and gone_at(ws, repo, target):
        from . import work  # work imports this module

        # The repair takes each recorded folder, another repository's too.
        line = work.shared_line(ws)
        if line:
            raise Failure(line)
        # git exits 1 for the folder it is given, and repairs it all the same.
        run_git(["worktree", "repair", str(target)], layout.path(ws, repo))


def check_unlocked(ws: layout.Workspace, repo: str, target: Path, found: Listed) -> None:
    """Refuses the worktree found, at target, where the user locked it."""
    if found.locked and not found.kit:
        record = gone_at(ws, repo, target)
        admin = record.admin if record else layout.gitdir_of(target)
        raise Failure(unlock_step(layout.path(ws, repo), target, admin))


def check_removable(
    ws: layout.Workspace,
    repo: str,
    target: Path,
    found: Listed,
    branch: str,
    dirty: str | None,
    fix: str = "",
    mend: bool = False,
) -> None:
    """The refusals of the worktree found, at target, that hold for a cancel as for a removal.
    branch: the one the folder is for; a peer is detached.
    dirty: the kind, as for uncommitted, of a worktree other than a peer whose uncommitted
    changes are refused; None where the caller drops them.
    fix: ends the refusal of another branch, or of a peer's.
    mend: the caller goes on to remove, so a missing .gitignore is put back:
    without it, ignored files count as untracked."""
    if found.peer and found.branch and target.is_dir():
        step = f"; ask the user to run `git -C {shlex.quote(str(target))} switch --detach`"
        raise Failure(f"the peer {target} has {found.branch} checked out{fix or step}")
    if found.branch not in (None, branch):
        if fix:
            raise Failure(f"{target} has {found.branch} checked out in place of {branch}{fix}")
        raise Failure(switched(layout.path(ws, repo), target, found.branch, branch))
    if found.path != os.path.realpath(target):
        raise Failure(f"git records the worktree {target} as {found.path}; use that spelling")
    check_whole(target)
    if target.is_dir():
        unfinished(layout.path(ws, repo), target)
    check_unlocked(ws, repo, target, found)
    if mend and target.is_dir():
        restore_missing(target, ".gitignore")
    if found.peer and not found.locked and not target.is_dir():
        check_gone_peer(layout.path(ws, repo), target, found.head)
    if found.peer and target.is_dir():
        check_peer(target, removing=True)
    elif dirty and target.is_dir() and (lines := removal_lines(target)):
        raise uncommitted(target, dirty, lines)
    check_submodules(ws, repo, target)


def commits_outside(
    primary: Path,
    target: Path,
    head: str | None,
    branch: str,
    tip: str | None,
    refs: Sequence[str],
    env: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """The commits outside refs of branch, at tip, and of the worktree at target, whose HEAD
    is head, by the place that has them: branch, or the HEAD, detached where it is not at tip.
    env: variables added to git's environment."""
    places = {branch: [tip]} if tip else {}
    if head and head != tip:
        beside = [f"^{tip}"] if tip else []
        places[f"the detached HEAD {head[:12]} of {target}"] = [head, *beside]
    out = {
        place: git("rev-list", *revs, "--not", *refs, cwd=primary, env=env).split()
        for place, revs in places.items()
    }
    return {place: commits for place, commits in out.items() if commits}


def removal(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: str | None,
    listed: list[Listed],
    fetch: bool = True,
    remote_base: bool = False,
    squashed: Collection[str] = (),
    ended: Collection[str] = ("merged",),
    mend: bool = False,
) -> Removal | None:
    """None where the folder holds none and no task branch of it stands.
    listed: the Listed of each worktree of repo.
    fetch: fetch origin before a feature's test.
    remote_base: as for holding_refs.
    squashed: the commits whose changes are known to stand elsewhere (check_late);
    a task's HEAD or branch at one skips its test.
    ended: the states, merged and closed (unmerged), in which the last PR of a feature
    lets the commits its head holds go; none asks the host for no PR.
    mend: as for check_removable."""
    primary = layout.path(ws, repo)
    target = layout.path(ws, repo, feature, task)
    branch = feature if task is None else task_branch(feature, task)
    at = os.path.realpath(target)
    found = next((entry for entry in listed if workspace.same_path(entry.path, at)), None)
    if found is None:
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} is not a worktree of {repo}; move or delete it")
        # A removal that was killed, or that git failed on the folder, leaves the task's branch.
        tip = tip_of(primary, branch) if task is not None else None
        if task is None or tip is None:
            return None
        squashed = squashed or judged_heads(ws, repo, feature, task)
        if tip not in squashed:
            check_squashed(primary, repo, feature, task, branch, tip)
        return Removal(repo, primary, target, branch, None, tip)
    dirty = "feature" if task is None else "task"
    check_removable(ws, repo, target, found, branch, dirty, mend=mend)
    if found.peer:
        return Removal(repo, primary, target, None, found.head, peer=True)
    present = target.is_dir()
    if task is None and fetch and has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
            if tracking.upstream_of(ws, repo) is not None:
                history.fetch_upstream(primary)
        except Failure as error:
            print(f"epc: {error}; the removal of {target} checks against the local refs")
    refs, holders = holding_refs(primary, repo, feature, task, remote_base)
    tip = tip_of(primary, branch)
    if task is not None:
        squashed = squashed or judged_heads(ws, repo, feature, task)
    heads = [found.head] if task is not None else [found.head, tip]
    revs, closed = [rev for rev in heads if rev and rev not in squashed], None
    if revs and git("rev-list", "--max-count=1", *revs, "--not", *refs, cwd=primary):
        if task is not None:
            raise Kept(
                f"task {task} of {repo} is unfinished: its HEAD has commits that are not on {holders}",
                task_fixes(task, feature),
            )

        def unmerged(places: Iterable[str]) -> str:
            said = [f"{branch} of {repo}" if place == branch else place for place in places]
            has = "has" if len(said) == 1 else "have"
            return f"{' and '.join(said)} {has} commits that are not on {holders}"

        try:
            known = history.grafts(ws, repo, *revs, *refs)
            brought = history.ending_pull(ws, repo, branch, revs[-1])
            pull = ended_pull(ws, repo, branch, ended)
            merged = pull is not None and pull.state == "merged"
            text = None
            if "closed" in ended:  # epc sync names the way out itself.
                if brought:
                    text = merged_text(ws, repo, brought)[0]
                elif merged:
                    text = late_text(ws, repo, branch)
        except (provider.HostError, Failure) as error:
            # epc sync alone holds a base to origin's.
            rerun = "epc sync" if remote_base else f"epc worktree remove {shlex.quote(feature)}"
            reason = unmerged(commits_outside(primary, target, found.head, branch, tip, refs))
            raise Failure(
                f"{reason}; cannot read the merged PRs: {error}; run `{rerun}` again"
            ) from None
        if "merged" in ended:
            refs += [one.sha for one in (brought, pull if merged else None) if one]
        with history.replacing(primary, known) as env:
            late = commits_outside(primary, target, found.head, branch, tip, refs, env)
        if late and (merged or pull is None):
            kept = "the folder" if present else "the branch"
            why = f"{kept} stays until they are merged"
            if brought:
                why = history.ended_reason(branch, brought)
            if text and present and is_detached(target):
                # The text's command moves the branch, and names the branch's commits alone.
                first = f"the feature worktree {target} is detached at {revs[0][:12]}; "
                if set(late) != {branch}:
                    first = f"run {branch_step(primary, revs[0])}, then "
                text = first + switch_by_user(target, branch)
            raise Kept(unmerged(late), text or why)
        if late and pull:
            check_past(primary, target, found.head, branch, tip, pull)
            closed = pull
    if task is not None and tip and tip not in squashed:
        check_squashed(primary, repo, feature, task, branch, tip)
    return Removal(repo, primary, target, branch, found.head, tip, closed=closed)


def ended_pull(
    ws: layout.Workspace, repo: str, branch: str, states: Collection[str]
) -> provider.Details | None:
    """The PR that ended branch, in one of states, with none open:
    the last at origin where it closed unmerged, else the merged one (tracking.merged_pull),
    whose head the primary gets. Raises HostError and Failure."""
    host, own = tracking.served(ws, repo)
    if host is None or not states:
        return None
    session = provider.session_of(host, ws.root)
    if "closed" in states and (closed := tracking.closed_pull(session, own, branch)):
        return closed
    merged = tracking.merged_pull(session, None, own, branch) if "merged" in states else None
    if merged:
        history.fetch_head(ws, repo, merged)
    return merged


def late_text(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """merged_text for branch; None where no PR of its feature merged."""
    host, own = tracking.served(ws, repo)
    assert host is not None
    issues = tracking.Issues(provider.session_of(host, ws.root), [own])
    pull, issue = tracking.merged_work(issues, issues.feature(branch, own), own, branch)
    return merged_text(ws, repo, pull, known=issue is not None)[0] if pull else None


def discard_step(primary: Path, target: Path, branch: str) -> str:
    """The step that deletes the feature branch and its worktree target, commits included."""
    own = f"git -C {shlex.quote(str(primary))}"
    return (
        f"run `{own} worktree remove {shlex.quote(str(target))}`, then "
        f"`{own} branch -D {shlex.quote(branch)}`"
    )


def branch_step(primary: Path, head: str) -> str:
    """The command that keeps the commits of a detached HEAD."""
    return f"`git -C {shlex.quote(str(primary))} branch <name> {head[:12]}`"


def check_past(
    primary: Path,
    target: Path,
    head: str | None,
    branch: str,
    tip: str | None,
    pull: provider.Details,
) -> None:
    """Refuses a branch, at tip, or a HEAD of its worktree at target, head,
    holding commits past the head of pull, and a primary that lacks that head."""
    if not has_commit(primary, pull.sha):
        raise Failure(
            f"{primary} does not have {pull.sha[:12]}, the head of {pull.reference}, the PR of {branch} "
            f"that closed unmerged; run `git -C {shlex.quote(str(primary))} fetch origin "
            f"pull/{pull.number}/head`"
        )
    past = commits_outside(primary, target, head, branch, tip, [pull.sha])
    if past:
        said = " and ".join(
            f"{place} has the commits {', '.join(commit[:12] for commit in commits)}"
            for place, commits in past.items()
        )
        fix = "open a PR for them"
        if head and set(past) != {branch}:
            fix = f"run {branch_step(primary, head)} and {fix}"
        raise Failure(
            f"{said} after {pull.sha[:12]}, the head of {pull.reference}, which closed unmerged; "
            f"{fix}, or {discard_step(primary, target, branch)}"
        )


def check_squashed(
    primary: Path, repo: str, feature: str, task: str, branch: str, tip: str
) -> None:
    """Refuses a task branch, at tip, whose changes its feature branch lacks:
    merging the branch into the feature yields a tree other than the feature's.
    A git merge-tree that fails to run refuses too, leaving the branch's deletion to the user."""
    run = subprocess.run(
        ["git", "merge-tree", "--write-tree", f"refs/heads/{feature}", tip],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    by_hand = (
        f"once {feature} has the changes of task {task}, run "
        f"`git -C {shlex.quote(str(primary))} branch -D {shlex.quote(branch)}`"
    )
    if run.returncode == 1:
        raise Kept(f"the changes of task {task} conflict with {feature}", by_hand)
    if run.returncode != 0:
        raise Kept(
            f"git merge-tree --write-tree {feature} {branch} exited {run.returncode} in {primary}",
            by_hand,
        )
    if run.stdout.split("\n", 1)[0].strip() != git(
        "rev-parse", f"refs/heads/{feature}^{{tree}}", cwd=primary
    ):
        raise Kept(
            f"task {task} of {repo} is unfinished: {branch} has changes that are not on {feature}",
            task_fixes(task, feature),
        )


def merged_text(
    ws: layout.Workspace,
    repo: str,
    pull: provider.Details,
    task: layout.Task | None = None,
    rerun: str = "the command",
    known: bool = True,
) -> tuple[str, bool]:
    """(a text, whether it names anything left to handle).
    The text says that pull merged, and the way out for what its head lacks of task,
    or of its feature branch where nothing of task stands here:
    each last commit, and the task's worktree with uncommitted changes.
    rerun: what a failed fetch says to run again.
    known: whether pull belongs to the feature's issue; else no command drops anything."""
    heads = heads_of(ws, repo, pull.head, task)
    if task and not heads:
        return merged_text(ws, repo, pull, None, rerun, known)
    primary, place = layout.path(ws, repo), layout.path(ws, repo, pull.head, task)
    try:
        history.fetch_head(ws, repo, pull)
    except Failure as error:
        text = f"cannot read the head of {pull.reference}: {error}; run {rerun} again"
        raise Failure(text) from None
    late: Sequence[str] = [at for at in heads if not is_ancestor(primary, at, pull.sha)]
    if task and (commit := landed_commit(ws, repo, pull.head, task, pull)):
        try:
            check_late(ws, repo, pull.head, task, commit, pull.sha)
            late = []
        except Kept as error:
            late = error.heads
    left = [
        at[:12]
        for at in dict.fromkeys(late)
        if not any(at != to and is_ancestor(primary, at, to) for to in late)
    ]
    clear = f"git -C {shlex.quote(str(place))} reset --keep {pull.sha[:12]}"
    if task:
        clear = f"epc task cancel {task} --reason <text>"
        changed = live_record(place) is not None and uncommitted_lines(place)
        left += [f"the uncommitted changes in {place}"] if changed else []
    merged = f"{pull.reference}, the PR of {pull.head}, merged"
    if left:
        merged += f" without {' and '.join(left)}; take what you need of that into a new feature"
        return (f"{merged}, then run `{clear}`" if known else merged), True
    if task and known:
        return f"{merged}; run `{clear}`", True
    return f"{merged}; {history.NEW_BRANCH}", False


def merged_by(
    found: tuple[provider.Session, provider.Details, str], rerun: str | None = None
) -> provider.Details | None:
    """The merged PR of the feature that found, a tracking.feature_issue answer, gives.
    An unread host refuses, naming rerun."""
    session, issue, branch = found
    try:
        return tracking.merged_pull(session, issue, needed=True)
    except provider.HostError as error:
        again = f"`{rerun}`" if rerun else "the command"
        text = f"cannot read the PRs of {branch}: {error}; run {again} again"
        raise tracking.Unread(text, issue.reference, str(error), host=True, error=error) from None


def check_going_on(
    ws: layout.Workspace,
    repo: str,
    found: tuple[provider.Session, provider.Details, str],
    taker: str | None = None,
    rerun: str | None = None,
    task: layout.Task | None = None,
) -> None:
    """Refuses a feature whose PR merged, by merged_text, else a closed issue.
    found: as for merged_by. taker: what takes an open issue; None passes a closed one."""
    again = f"`{rerun}`" if rerun else "the command"
    pull = merged_by(found, rerun)
    if pull:
        raise Failure(merged_text(ws, repo, pull, task, again)[0])
    if taker and found[1].state != "open":
        raise Failure(
            f"{found[1].reference} is closed; {taker} takes an open feature issue: "
            f"run `{tracking.state_command(found[1], 'open')}`"
        )


def task_issue(
    ws: layout.Workspace, task: layout.Task, rerun: str | None = None
) -> tuple[provider.Session, provider.Details, str]:
    """(session, feature issue, branch) of task, as tracking.feature_issue gives them.
    Refuses as check_going_on does."""
    found = tracking.feature_issue(ws, task.repo, task.number, command=None, rerun=rerun)
    check_going_on(ws, task.repo, found, "a task", rerun, task)
    return found


def abort_fix(feature: str) -> str:
    return f"epc feature merge --abort {shlex.quote(feature)}"


def task_fixes(task: str, feature: str) -> str:
    if task == MERGE_TASK:
        return (
            f"run `epc feature merge --continue {shlex.quote(feature)}`, or `{abort_fix(feature)}`"
        )
    return (
        f"run `{tracking.finish_command(task, message=tracking.MESSAGE)}`, or "
        f"`epc task cancel {task} --reason <text>`"
    )


def open_tasks(ws: layout.Workspace, feature: str, listed: dict[str, list[Listed]]) -> list[Path]:
    """listed: repo -> the Listed of each of its worktrees."""
    folder = os.path.realpath(layout.task_home(ws, feature)) + os.sep
    return [
        Path(entry.path)
        for repo in listed
        for entry in listed[repo]
        if entry.path.startswith(folder)
    ]


def in_use(
    ws: layout.Workspace, repo: str, branch: str, again: str, own: Path | None = None
) -> str | None:
    """Why branch must stay, naming again as the command to run once it need not:
    a worktree other than own has it checked out, or rebases or bisects it.
    git tells by refusing a fetch into branch, tried without writing or leaving primary,
    whatever the user's config says of submodules and protocols."""
    primary, ref = layout.path(ws, repo), f"refs/heads/{branch}"
    options = ("-q", "--dry-run", "--no-write-fetch-head", "--no-tags", "--no-auto-gc")
    args = ("fetch", *options, ".", f"{ref}:{ref}")
    run = run_git(args, primary, {"GIT_ALLOW_PROTOCOL": "file"}, limited=False)
    held = re.search(r"checked out at '(.*)'", run.stderr)
    if run.returncode == 0 or not held and tip_of(primary, branch) is None:
        return None
    if not held:
        raise Failure(
            f"git {' '.join(args)}: {one_line(run.stderr)}; once that is fixed, run `{again}`"
        )
    at = held[1]
    if own is not None and os.path.realpath(at) == os.path.realpath(own):
        return None
    record = gone_at(ws, repo, at)
    if record:
        return f"{branch} stays: {layout.gone_line(primary, record)}; then run `{again}`"
    return f"{branch} stays: {at} has it checked out, or rebases or bisects it; once {at} is off it, run `{again}`"


def delete_branch(
    ws: layout.Workspace, repo: str, branch: str, tip: str, again: str, echo: bool = False
) -> None:
    """Deletes branch and its config where it is still at tip, the commit its judgement read,
    and no worktree uses it; a branch already gone is no error.
    again: the command that deletes it after a refusal.
    echo prints each git command."""
    primary = layout.path(ws, repo)
    held = in_use(ws, repo, branch, again)
    if held:
        raise Failure(held)
    try:
        shown("update-ref", "-d", f"refs/heads/{branch}", tip, cwd=primary, echo=echo)
    except Failure:
        now = tip_of(primary, branch)
        if now == tip:
            raise
        if now:
            raise Failure(
                f"{branch} stays in {primary}: it moved from {tip[:12]} to {now[:12]} during the "
                f"removal; to drop it all the same, run `{again}`"
            ) from None
    section = f"branch.{branch}"
    keys = git("config", "--local", "--list", "--name-only", cwd=primary).splitlines()
    if any(key.rpartition(".")[0] == section for key in keys):
        shown("config", "--local", "--remove-section", section, cwd=primary, echo=echo)


def drop(
    ws: layout.Workspace, removal: Removal, rerun: str, echo: bool = False, cancel: bool = False
) -> None:
    """Refuses a worktree whose HEAD, branch, uncommitted changes or submodules' commits
    are no longer those judged, or that a live run is adding.
    echo prints each git command. cancel: rerun also deletes a branch that stays."""
    primary, target, branch = removal.primary, removal.target, removal.branch
    at = os.path.realpath(target)
    entry = next((entry for entry in worktrees(primary) if entry.path == at), None)
    head = entry.head if entry else removal.head
    if target.is_dir():
        unfinished(primary, target)
    tip = tip_of(primary, branch) if branch else None
    status = removal_lines(target) if target.is_dir() else removal.status
    alone, forced = submodules_alone(ws, removal.repo, target)
    changed = [f"its HEAD is now at {head[:12]}"] if head and head != removal.head else []
    if tip and tip != removal.tip:
        changed.append(f"{branch} is now at {tip[:12]}")
    # A folder that is gone loses only git's record: the branch it names stays.
    if target.is_dir() and entry and entry.branch not in (None, removal.branch):
        changed.append(f"it has {entry.branch} checked out")
    changed += alone
    if status != removal.status:
        paths = dict.fromkeys(line[3:] for line in sorted({*status} ^ {*removal.status}))
        changed.append(
            f"its uncommitted changes differ in {some(paths)}: commit or discard them, "
            "or have git ignore what the teardown writes"
        )
    if changed:
        raise Failure(
            f"{target} changed during its removal and stays{f' with {branch}' if tip else ''}: "
            f"{'; '.join(changed)}; run `{rerun}` again"
        )
    if entry:
        check_unlocked(ws, removal.repo, target, entry)
    admin = next(
        (
            admin
            for admin, recorded in layout.admin_records(primary)
            if os.path.realpath(recorded) == at
        ),
        None,
    )
    unlock = entry is not None and entry.locked and entry.kit
    if entry and unlock:
        if entry.peer and admin:
            layout.save_mark(admin, entry.reason)
        shown("worktree", "unlock", str(target), cwd=primary, echo=echo)
    force = ["--force"] if removal.force or forced else []
    if entry or os.path.lexists(target):
        # A user's config may hide untracked files, which git would then delete.
        remove = ("-c", "status.showUntrackedFiles=all", "worktree", "remove", *force)
        try:
            shown(*remove, str(target), cwd=primary, echo=echo)
        except Failure as error:
            # Another command may have removed it meanwhile.
            left = next((one for one in worktrees(primary) if one.path == at), None)
            if left or os.path.lexists(target):
                if entry and unlock and left and not left.locked:
                    lock_again = ("worktree", "lock", "--reason", entry.reason, str(target))
                    shown(*lock_again, cwd=primary, echo=echo)
                    if admin:
                        layout.save_mark(admin, None)
                said = str(error).partition(": ")[2].removeprefix("fatal: ")
                raise Failure(
                    f"{target} stays{f' with {branch}' if tip else ''}: git cannot remove it: "
                    f"{said.removesuffix(', use --force to delete it')}; run `{rerun}` again"
                ) from None
    if branch and removal.tip:
        by_hand = f"git -C {shlex.quote(str(primary))} branch -D {shlex.quote(branch)}"
        again = rerun if cancel else by_hand
        delete_branch(ws, removal.repo, branch, removal.tip, again, echo)


def remove_all(
    ws: layout.Workspace,
    removals: Iterable[Removal],
    rerun: str,
    echo: bool = False,
    cancel: bool = False,
) -> list[str]:
    """A failing teardown keeps its worktree; rerun removes it.
    echo prints each git command. cancel: as for drop.
    Returns the failures."""
    failed = []
    for plan in removals:
        if plan.closed is not None:
            print(
                f"epc: dropping {plan.branch} of {plan.repo} at {plan.tip}, its PR {plan.closed.reference} closed "
                "unmerged",
                flush=True,
            )
        try:
            # A killed removal leaves files missing: the teardown may need them,
            # and git refuses to remove a worktree without them.
            present = (plan.target / ".git").is_file()
            if present:
                restore_missing(plan.target)
            workspace.teardown(ws, plan.repo, plan.target)
            if present and (plan.target / ".git").is_file():
                restore_missing(plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix the failure, then run `{rerun}` again")
            continue
        try:
            drop(ws, plan, rerun, echo, cancel)
        except Failure as error:
            failed.append(str(error))
            continue
        print(
            f"epc: removed the peer {plan.target}"
            if plan.peer
            else f"epc: removed {plan.target}"
            + (f" and its branch {plan.branch}" if plan.tip else "")
        )
        sys.stdout.flush()
    return failed


def end(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    dropping: Ending,
    rerun: str,
) -> list[str]:
    """Removes what discarding judged.
    A task folder's peers go first.
    A failing teardown keeps its worktree; a kept peer keeps the other worktrees of its task folder,
    so rerun finds the folder.
    Returns the failures."""
    failed = []
    folders, branches = dropping
    for folder, held, removals in folders:
        if held is None:
            failed += remove_all(ws, removals, rerun, cancel=True)
        else:
            peers = [removal for removal in removals if removal.peer]
            rest = [removal for removal in removals if not removal.peer]
            kept = remove_all(ws, peers, rerun, cancel=True)
            failed += kept or remove_all(ws, rest, rerun, cancel=True)
        for name in ws.repos:
            workspace.drop_folder(folder / name)  # empty where git was killed early
        remove_empty(folder, ws.root)
    for branch, tip in branches.items():
        try:
            delete_branch(ws, repo, branch, tip, rerun)
        except Failure as error:
            failed.append(str(error))
    return failed


def ended_branches(primary: Path, feature: str) -> list[str]:
    return git(
        "for-each-ref",
        "--format=%(refname:lstrip=2)",
        f"refs/heads/{task_branch(feature, '')}",
        cwd=primary,
    ).splitlines() + [feature]


def discarding(
    ws: layout.Workspace, repo: str, feature: str, rerun: str, task: str | None = None
) -> Ending:
    """Judges what a cancel drops, and removes nothing.
    Covers each task folder holding a worktree of repo other than a peer, with its peers,
    and repo's feature worktree, with the feature folder's peers
    where no other repo's feature worktree stays there.
    The branches are the task branches of feature and its feature branch.
    With task, covers only that task's folder and branch.
    In a task folder, another repo's worktree is a peer, locked or not;
    a merge folder may also hold the merge's worktree of another repo.
    The uncommitted changes of a task worktree, and an operation under way there, are dropped;
    those of a feature worktree are refused.
    rerun: the command to run again."""
    listed = all_worktrees(ws)
    primaries = {name: layout.path(ws, name) for name in listed}
    refusals = []

    def entry_at(name: str, task: str | None) -> Listed | None:
        at = os.path.realpath(layout.path(ws, name, feature, task))
        return next((entry for entry in listed[name] if workspace.same_path(entry.path, at)), None)

    def held(name: str, task: str | None) -> Removal | None:
        target = layout.path(ws, name, feature, task)
        found = entry_at(name, task)
        if found is None:
            return None
        repair_gitfile(ws, name, target)
        present = target.is_dir()
        branch = feature if task is None else task_branch(feature, task)
        merging = task == MERGE_TASK and found.branch == branch
        found.peer = found.peer or bool(task) and name != repo and not merging
        if found.peer:
            step = f"`git -C {shlex.quote(str(target))} switch --detach`"
        else:
            step = f"`git -C {shlex.quote(str(target))} switch {shlex.quote(branch)}`"
        who = "ask the user to " if found.peer or task is None else ""
        fix = f"; {who}run {step}, then run `{rerun}` again"
        # Of a folder that is gone only the record goes: another branch it recorded stays.
        expected = branch if present else found.branch or branch
        dirty = "feature" if task is None else None
        try:
            check_removable(ws, name, target, found, expected, dirty, fix, mend=True)
        except Failure as error:
            refusals.append(str(error))
            return None
        own = task is not None and not found.peer
        # A second reading of any other worktree would take in what was written since its refusals.
        status = removal_lines(target) if own and present else ()
        judged = Removal(
            name, primaries[name], target, None, found.head, None, status, found.peer, force=own
        )
        if found.peer or found.branch not in (None, branch):
            return judged
        return judged._replace(branch=branch, tip=tip_of(primaries[name], branch))

    prefix = os.path.realpath(layout.task_home(ws, feature)) + os.sep
    tasks = [] if task is None else [task]
    for entry in listed.get(repo, []) if task is None else []:
        name = Path(entry.path).parent.name
        name = folder_task(name) or name
        if not entry.peer and entry.path.startswith(prefix) and name not in tasks:
            tasks.append(name)
    folders: list[tuple[Path, str | None, list[Removal]]] = [
        (
            layout.path(ws, repo, feature, held_task).parent,
            held_task,
            [found for found in (held(name, held_task) for name in listed) if found],
        )
        for held_task in tasks
    ]
    if task is None:
        # Another repo's feature worktree stays, and with it the feature folder's peers:
        # what stays is not judged.
        found_in = {name: entry_at(name, None) for name in listed}
        stays = any(
            entry and not entry.peer and layout.path(ws, name, feature).is_dir()
            for name, entry in found_in.items()
            if name != repo
        )
        goes = [
            name
            for name, entry in found_in.items()
            if name == repo or entry and entry.peer and not stays
        ]
        folders.append(
            (
                layout.path(ws, repo, feature).parent,
                None,
                [found for found in (held(name, None) for name in goes) if found],
            )
        )
    # A refused worktree is missing from folders, so its branch would read as in use.
    if refusals:
        raise Failure("; ".join(refusals))
    judged = [found for _, _, removals in folders for found in removals]
    taken = [found.branch for found in judged if found.repo == repo]
    primary = primaries[repo]
    names = ended_branches(primary, feature) if task is None else [task_branch(feature, task)]
    tips = {name: tip_of(primary, name) for name in names if name not in taken}
    branches = {name: tip for name, tip in tips.items() if tip}
    used = [in_use(ws, repo, name, rerun) for name in branches] + [
        in_use(ws, found.repo, found.branch, rerun, found.target)
        for found in judged
        if found.branch and found.tip
    ]
    said = [one for one in used if one]
    if said:
        raise Failure("; ".join(said))
    return folders, branches


def discard(
    ws: layout.Workspace, repo: str, feature: str, dropping: Ending, rerun: str
) -> list[str]:
    """Prints each commit that dropping, discarding's result, drops:
    that of each branch, and the HEAD of each worktree off its branch's.
    Returns the failures."""
    folders, branches = dropping
    for branch, tip in branches.items():
        print(f"epc: dropping {branch} of {repo} at {tip}")
    for found in (found for _, _, removals in folders for found in removals):
        if found.tip:
            print(f"epc: dropping {found.branch} of {found.repo} at {found.tip}")
        if not found.peer and found.target.is_dir() and found.head != found.tip:
            print(f"epc: dropping the HEAD of {found.target} at {found.head}")
    sys.stdout.flush()
    return end(ws, repo, feature, dropping, rerun)


def remove_empty(folder: Path, root: Path) -> None:
    for found in (folder, *folder.parents):
        if found == root or root not in found.parents:
            return
        if not workspace.drop_folder(found):
            return


def branch_held(ws: layout.Workspace, name: str) -> bool:
    primaries = (layout.path(ws, repo) for repo in ws.repos)
    return any(
        (primary / ".git").is_dir() and has_ref(primary, f"refs/heads/{name}")
        for primary in primaries
    )


def removes_task(ws: layout.Workspace, name: str) -> bool:
    """Whether `epc worktree remove` reads name as a task: a typed task holding `#`
    that no repo has as a branch. <n>.<k> alone names a branch."""
    return "#" in name and bool(layout.TYPED_TASK.fullmatch(name)) and not branch_held(ws, name)


def named_step(ws: layout.Workspace, name: str) -> str | None:
    """The refusal of a task's branch or a listed path given for a branch; None for others."""
    parts = tuple(name.split("/"))
    if parts[0] == "task" and len(parts) > 2:
        what, feature, folder = "branch", "/".join(parts[1:-1]), parts[-1]
    else:
        _, feature, folder = layout.laid_out(ws, parts)
        listed = feature not in (None, layout.PRIMARY) and "" not in parts
        # fix/app is the folder of a feature too, whose branch may be gone.
        at = ws.root / name / ("" if folder else ".git")
        if not listed or branch_held(ws, name) or not at.exists():
            return None
        what = "folder"
    assert feature is not None
    if folder == MERGE_TASK:
        return f"{name} is the {what} of a merge; run `{abort_fix(feature)}`"
    task = None if folder is None else folder_task(folder)
    if folder is not None and task is None:
        return None
    of = "a feature worktree" if task is None else "a task"
    return f"{name} is the {what} of {of}; run `epc worktree remove {task or shlex.quote(feature)}`"


def remove(names: list[str], cwd: str | Path | None = None) -> int:
    """Every refusal, of every branch, comes before any worktree is removed;
    a failing teardown keeps its worktree and exits 1.
    A task not yet finished has its line set back to Planned (replan)."""
    ws = load(cwd)
    names = [name.removesuffix("/") for name in names]
    task = task_named(ws, names[0], cwd) if removes_task(ws, names[0]) else None
    if any(removes_task(ws, name) for name in names[1:]) or task is not None and len(names) > 1:
        raise Failure(
            "name feature branches or one task: run `epc worktree remove <branch>...`, or "
            "`epc worktree remove <task>`"
        )
    if task is None:
        for name in names:
            if layout.TYPED_TASK.fullmatch(name) and not branch_held(ws, name):
                raise Failure(
                    f"{name} is not a branch; to remove the task's folder, run "
                    f"`epc worktree remove {task_named(ws, name, cwd)}`"
                )
            if step := named_step(ws, name):
                raise Failure(step)
        return remove_folders(ws, names, ended=("merged", "closed"))
    repo = task.repo
    rerun = shlex.join(["epc", "worktree", "remove", *names])
    found = task_features(ws, repo, task) or task_features(ws, repo, task, peers=True)
    if not found:
        raise Failure(f"{task} has no worktree")
    if len(found) > 1:
        raise Failure(
            f"{task} has task folders on several branches: {', '.join(found)}; run "
            f"`git -C {shlex.quote(str(layout.path(ws, repo)))} worktree remove <folder>` on each stale one"
        )
    commit = task_commit(ws, repo, found[0], task)
    try:
        judged = check_late(ws, repo, found[0], task, commit) if commit is not None else ()
        remove_folders(ws, found, rerun, task, squashed=judged)
    except Failure as error:
        merged = None
        # An unread host leaves the refusal as it is.
        with contextlib.suppress(Failure):
            pull = merged_by(tracking.feature_issue(ws, repo, task.number, command=None))
            merged = merged_text(ws, repo, pull, task)[0] if pull else None
        errors = error.errors if isinstance(error, Refusals) else [error]
        raise Failure(kept_text(errors, merged)) from None
    if commit is None:
        replan(ws, repo, found[0], task)
    return 0


def replan(ws: layout.Workspace, repo: str, feature: str, task: layout.Task) -> None:
    """A Blocked line stays, and so does the line of a closed issue
    or of a feature another orchestrator owns.
    A failure warns; tracking.Owned warns with its own message."""
    if tracking.served(ws, repo)[0] is None:
        return
    reference, owner = f"{repo}#{task.number}", []

    def planned(text: str) -> str:
        lines, newline = body.lines_of(text)
        held = tracking.task_lines(lines, repo).get(task)
        owner[:] = [tracking.other_owner(session, text)]
        if held is None or held[1].rank != fields.STARTED or held[1].blocked or owner[0]:
            return text
        lines[held[0]] = fields.TaskLine(task.name, held[1].title, fields.PLANNED_STATUS).text()
        return newline.join(lines)

    try:
        session, issue, _ = tracking.feature_issue(ws, repo, task.number, command=None)
        if issue.state != "open":
            return
        reference = issue.reference
        if session.edit_body(issue.repo, issue.number, planned):
            print(f"{reference} task {task}: {fields.PLANNED_STATUS}", flush=True)
        elif owner and owner[0]:
            print(
                f"epc: {reference}: task {task}'s line stays as it is: {owner[0]} owns {feature}",
                flush=True,
            )
    except tracking.Owned as error:
        print(f"epc: {error}", flush=True)
    except (tracking.Unread, Failure, provider.HostError) as error:
        reason = error.reason if isinstance(error, tracking.Unread) else error
        print(
            f"epc: {reference}: cannot write task {task}'s line: {reason}; run "
            f"`epc task start {task} --take` again",
            flush=True,
        )


def task_features(ws: layout.Workspace, repo: str, task: str, peers: bool = False) -> list[str]:
    """The features whose folders hold task, one deleted by hand or its branch gone included,
    or where there are none, those whose branch of task alone a killed removal left.
    peers: a folder counts too where only the worktrees of other repos are left in it."""
    primary, root = layout.path(ws, repo), ws.root.resolve()
    out = []
    listed = all_worktrees(ws) if peers else {repo: worktrees(primary)}
    for name, entries in listed.items():
        for found in entries:
            place = Path(found.path)
            if found.peer and not peers or root / layout.TASKS not in place.parents:
                continue
            laid, feature, held = layout.laid_out(ws, place.relative_to(root).parts)
            if laid == name and held == task_folder(task) and feature not in out:
                assert feature
                out.append(feature)
    if not out:
        alone = "refs/heads/" + task_branch("**", task)
        names = git("for-each-ref", "--format=%(refname:lstrip=3)", alone, cwd=primary).splitlines()
        out = [name.removesuffix(f"/{task_folder(task)}") for name in names]
    return out


def task_feature(
    ws: layout.Workspace, repo: str, task: str, usage: str, missing: str | None = None
) -> str:
    """Refuses several features, naming usage with the branch,
    and none, naming missing, else usage."""
    found = task_features(ws, repo, task)
    if not found:
        raise Failure(f"{task} has no worktree; " + (missing or f"run `{usage}`"))
    if len(found) > 1:
        raise Failure(
            f"{task} has task folders on several branches: {', '.join(found)}; run `{usage}`"
        )
    return found[0]


def load(cwd: str | Path | None) -> layout.Workspace:
    """Refuses outside a workspace."""
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    return config.load_workspace(root)


def folder_removals(
    ws: layout.Workspace,
    branch: str,
    task: str | None,
    listed: dict[str, list[Listed]],
    squashed: Collection[str] = (),
    ended: Collection[str] = ("merged",),
) -> tuple[Path, list[Removal]]:
    """(folder, the Removal of each worktree in it).
    Refuses with every reason a worktree stays.
    listed: repo -> the Listed of each worktree of the repo.
    squashed and ended: as for removal."""
    name = branch if task is None else task_branch(branch, task)
    folder = layout.path(ws, next(iter(ws.repos)), branch, task).parent if ws.repos else ws.root
    refusals, removals = [], []
    if task is None:
        tasks = open_tasks(ws, branch, listed)
        merging = [path for path in tasks if path.parent.name == MERGE_TASK]
        tasks = [path for path in tasks if path.parent.name != MERGE_TASK]
        if merging:
            refusals.append(
                f"{branch} has a merge under way at {', '.join(map(str, merging))}; "
                f"{task_fixes(MERGE_TASK, branch)}"
            )
        if tasks:
            # A task folder holds a worktree for each of its repos.
            named = {path.parent: folder_task(path.parent.name) for path in tasks}
            opened = {
                folder: one
                for folder, one in named.items()
                if one
                and one.repo in listed
                and branch in task_features(ws, one.repo, one, peers=True)
            }
            if opened:
                steps = run_steps([f"epc worktree remove {one}" for one in opened.values()])
                refusals.append(
                    f"{branch} has open tasks in {', '.join(map(str, opened))}; run {steps}"
                )
            refusals += [
                f"{path} is not a worktree of a task; ask the user to move or remove it"
                for path in tasks
                if path.parent not in opened
            ]
    for repo in listed:
        try:
            found = removal(
                ws, repo, branch, task, listed[repo], squashed=squashed, ended=ended, mend=True
            )
            if found is None and task is None:
                check_moved(ws, repo, branch)
        except Failure as error:
            refusals.append(error)
            continue
        if found:
            removals.append(found)
    if refusals:
        raise Refusals(refusals)
    if not removals:
        raise Failure(f"{folder} has no worktree of {name}")
    return folder, removals


def remove_folders(
    ws: layout.Workspace,
    branches: Iterable[str],
    rerun: str | None = None,
    task: str | None = None,
    echo: bool = False,
    squashed: Collection[str] = (),
    ended: Collection[str] = ("merged",),
) -> int:
    """rerun: the command to run again after a failure; by default the one removing that branch.
    echo prints each git command.
    squashed and ended: as for removal."""
    branches = list(dict.fromkeys(branches))
    for branch in branches:
        for repo in ws.repos:
            repair_gitfile(ws, repo, layout.path(ws, repo, branch, task))
    listed = all_worktrees(ws)
    refusals, folders = [], []
    for branch in branches:
        try:
            found = folder_removals(ws, branch, task, listed, squashed, ended)
            folders.append((branch, *found))
        except Failure as error:
            refusals += error.errors if isinstance(error, Refusals) else [error]
    if refusals:
        raise Refusals(refusals)
    failed = []
    for branch, folder, removals in folders:
        again = rerun or f"epc worktree remove {shlex.quote(branch)}"
        failed += remove_all(ws, removals, again, echo)
        remove_empty(folder, ws.root)
    if failed:
        raise Failure("; ".join(failed))
    return 0


# A task named by an owner/repo that is no repo's origin, and the fix.
NO_ORIGIN = "the workspace has no repo whose origin is {own}"
ADD_REPO = "run `epc repo add <url>`"


def origin_repo(ws: layout.Workspace, own: str) -> str | None:
    """The workspace's repo whose origin is own, an owner/repo on the host."""
    return next(
        (name for name in ws.repos if tracking.served(ws, name)[1].lower() == own.lower()), None
    )


def task_named(ws: layout.Workspace, text: str, cwd: str | Path | None) -> layout.Task:
    """The task a user typed as text: <repo>#<n>.<k>, <owner>/<repo>#<n>.<k>, #<n>.<k> or <n>.<k>.
    A name without a repo takes the repo of the checkout holding cwd, else the one repo of ws."""
    match = layout.TYPED_TASK.fullmatch(text)
    if match is None:
        raise Failure(f"{text} is not a task; write {TASK_FORM}")
    own, repo, digits = match["own"], match["repo"], match["digits"]
    if own is not None:
        repo = origin_repo(ws, own)
        if repo is None:
            raise Failure(f"{NO_ORIGIN.format(own=own)}; {ADD_REPO}")
    elif repo is None:
        repo = current_repo(ws, cwd or Path.cwd())
        if repo is None:
            raise Failure(
                f"{text} does not name a repo, and the current directory is in none; write <repo>#{digits}, "
                f"<repo> one of {', '.join(ws.repos) or 'none'}"
            )
    return layout.Task(f"{chosen_repos(ws, [repo], ws.root)[0]}#{digits}")


def task_repo(ws: layout.Workspace, feature: str, task: str) -> str:
    """The repo of the task worktree in the task folder of feature:
    the repo the id task names,
    or for the merge task the folder's one checkout other than a peer."""
    if task != MERGE_TASK:
        repo = chosen_repos(ws, [layout.Task(task).repo], ws.root)[0]
        if not (layout.path(ws, repo, feature, task) / ".git").exists():
            raise Failure(f"{task} has no worktree")
        return repo
    found = [
        repo
        for repo in ws.repos
        if (layout.path(ws, repo, feature, task) / ".git").exists()
        and not is_peer(layout.path(ws, repo, feature, task))
    ]
    if len(found) != 1:
        raise Failure(
            f"the merge into {feature} has no worktree"
            if not found
            else f"the task folder of {task} has several task worktrees: {', '.join(found)}"
        )
    return found[0]


def task_start(primary: Path, feature: str, branch: str) -> str:
    """The commit the task branch forked from the feature branch at,
    as the feature's reflog holds it through a rewrite; else their merge base."""
    for how in (["--fork-point"], []):
        run = subprocess.run(
            ["git", "merge-base", *how, f"refs/heads/{feature}", f"refs/heads/{branch}"],
            cwd=primary,
            capture_output=True,
            text=True,
            env=config.project_env(),
        )
        if run.returncode == 0 and run.stdout.strip():
            return run.stdout.strip()
    raise Failure(f"{branch} shares no history with {feature}")


def raw(*args: str, cwd: str | Path) -> bytes:
    """git's stdout, the bytes git wrote; a failing git raises Failure with its stderr."""
    command, env = prepared(args)
    run = subprocess.run(command, cwd=cwd, capture_output=True, env=env)
    if run.returncode != 0:
        raise Failure(f"git {' '.join(args)}: {one_line(run.stderr.decode(errors='replace'))}")
    return run.stdout


def live_record(checkout: Path) -> Path | None:
    """git's record of the worktree at checkout.
    None for no worktree, or a .git file left by a deletion git could not complete."""
    admin = layout.gitdir_of(checkout)
    return admin if admin is not None and admin.is_dir() else None


def landed(ws: layout.Workspace, repo: str, feature: str, task: str) -> str | None:
    """task's newest commit on feature since its branch forked, a merged feature's included.
    None for none, for no branch, and for the merge task."""
    primary, named = layout.path(ws, repo), layout.task(task)
    if named is None or tip_of(primary, task_branch(feature, task)) is None:
        return None
    start = task_start(primary, feature, task_branch(feature, task))
    log = tracking.task_log(
        primary, repo, "--first-parent", f"refs/heads/{feature}", "--not", start
    )
    return next((commit for commit, _, tasks, _ in log if named in tasks), None)


def heads_of(ws: layout.Workspace, repo: str, feature: str, task: layout.Task | None) -> list[str]:
    """The heads of task's branch and worktree, or of feature's branch; none where none stands."""
    primary, checkout = layout.path(ws, repo), layout.path(ws, repo, feature, task)
    tip = tip_of(primary, task_branch(feature, task) if task else feature)
    heads = [tip] if tip else []
    if task and live_record(checkout) is not None:
        heads.append(git("rev-parse", "HEAD", cwd=checkout))
    return heads


def check_late(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task,
    commit: str,
    merged: str | None = None,
) -> list[str]:
    """Returns the heads of the branch and worktree of task, on feature as commit,
    for the removal to drop: each is the one commit was built from, or another branch contains it,
    or feature holds its change since then.
    merged: the head of feature's merged PR, which stands for feature.
    Refuses any other head, naming how a new task takes it in,
    and a feature that lacks commit, which origin's holds."""
    primary, checkout = layout.path(ws, repo), layout.path(ws, repo, feature, task)
    branch, kept = task_branch(feature, task), merged or f"refs/heads/{feature}"
    finish = tracking.finish_command(task, feature)
    if not is_ancestor(primary, commit, kept):
        raise Kept(
            f"{feature} does not have {commit[:12]}, the commit of {task} on origin",
            f"run `{finish}`",
        )
    tip, heads = tip_of(primary, branch), heads_of(ws, repo, feature, task)
    present = live_record(checkout) is not None
    made, _, built = (branch_config(primary, branch, BUILT_KEY) or "").partition(" ")
    if made != commit or not has_commit(primary, built):
        at = checkout if present else primary
        built = tip if tip and same_change(at, feature, branch, commit) else None

    def since(head: str) -> str | None:
        """The commit that head's change since the task's commit counts from.
        None where unknown: no commit it was built from,
        or a head that took in a part of feature before commit."""
        fork = git("merge-base", kept, head, cwd=primary)
        if is_ancestor(primary, commit, fork):
            return fork
        if built and fork == git("merge-base", kept, built, cwd=primary):
            return built
        return None

    def stands(head: str) -> bool:
        refs = git(
            "for-each-ref", "--format=%(refname)", "--contains", head, "refs/heads/", cwd=primary
        )
        if head == built or set(refs.split()) - {f"refs/heads/{branch}"}:
            return True
        start = since(head)
        if start is None:
            return False
        # A merge driver may leave a change out without a conflict.
        paths = changed_paths(primary, start, head)
        said = raw("check-attr", "-z", "merge", "--", *paths, cwd=primary) if paths else b""
        driven = {
            path for path, how in zip(paths, said.split(b"\0")[2::3]) if how != b"unspecified"
        }
        if driven & {*changed_paths(primary, kept, head)}:
            return False
        tree, conflicts = merge_tree(primary, kept, head, base=start)
        return not conflicts and tree == git("rev-parse", f"{kept}^{{tree}}", cwd=primary)

    late = [head for head in dict.fromkeys(heads) if not stands(head)]
    if not late:
        return heads
    named = shlex.quote(feature)
    host, own = tracking.served(ws, repo)
    add = f"`epc task add {own}#{task.number} --title <title>`, then " if host else ""
    new = f"{add}`epc task start {repo}#{task.number}.<k> {named}`"
    merges = ", then ".join(f"`git merge {head[:12]}`" for head in late)
    starts = [(start, head) for head in late if (start := since(head))]
    shows = ", ".join(f"`git diff {start[:12]} {head[:12]}`" for start, head in starts)
    raise Kept(
        f"{task} is on {feature} as {commit[:12]}, and {checkout if present else branch} has later "
        "work",
        f"for a new task, run {new}; in its worktree "
        + (f"see the later work with {shows}, then " if shows else "")
        + f"run {merges}, and redo what the merge leaves out; then run `{finish}`",
        late,
    )


def judged_heads(ws: layout.Workspace, repo: str, feature: str, task: str) -> Collection[str]:
    """check_late's heads of a task that is on feature; none for an unfinished one."""
    commit = landed(ws, repo, feature, task)
    return check_late(ws, repo, feature, layout.Task(task), commit) if commit else ()


def changed_paths(checkout: Path, old: str, new: str) -> list[str]:
    options = ("-r", "--name-only", "--no-renames", "--ignore-submodules=none", "-z")
    listed = raw("diff-tree", *options, old, new, cwd=checkout)
    return [path.decode(errors="replace") for path in listed.split(b"\0") if path]


def merged_task(
    checkout: Path, feature: str, branch: str, head: str
) -> tuple[str, str, str, list[str]]:
    """(where branch forked from feature, its tip, the tree of its change on head,
    the paths in conflict).
    git reads the merge's attributes from the files of checkout, the task's."""
    start, tip = (
        task_start(checkout, feature, branch),
        git("rev-parse", f"refs/heads/{branch}", cwd=checkout),
    )
    # The task's start as the base serves a feature rewritten under the task too.
    tree, conflicts = merge_tree(checkout, head, tip, base=start)
    return start, tip, tree, conflicts


def is_detached(checkout: Path) -> bool:
    if not (checkout / ".git").exists():
        return False
    run = subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"],
        cwd=checkout,
        capture_output=True,
        env=config.project_env(),
    )
    return run.returncode == 1


def some(names: Collection[str]) -> str:
    first, more = list(names)[:8], len(names) - 8
    return ", ".join(first) + (f" and {more} more" if more > 0 else "")


def uncommitted(checkout: Path, kind: str, lines: Sequence[str] | None = None) -> Failure:
    """kind: peer, feature or task.
    lines: the changes to name; None for all that uncommitted_lines gives."""
    fix = {
        "peer": "ask the user to discard",
        "feature": "ask the user to move or discard",
        "task": "commit or discard",
    }[kind]
    lines = uncommitted_lines(checkout) if lines is None else lines
    behind = [line[3:] for line in lines if line[:3] == " M " and is_behind(checkout, line[3:])]
    others = [line[3:] for line in lines if line[3:] not in behind]
    said = [f"{fix} the changes: {some(others)}"] if others else []
    if behind:
        git_in = ["git", "-C", str(checkout)]
        add, update = (
            shlex.join([*git_in, *command, *behind])
            for command in (["add"], ["submodule", "update"])
        )
        moved = f"run `{add}` and commit if the task moved them, else " if kind == "task" else ""
        said.append(f"for submodules not at the recorded commit, {moved}run `{update}`")
    named = f"the peer {checkout}" if kind == "peer" else checkout
    reason, then = f"{named} has uncommitted changes", "; ".join(said)
    return Kept(reason, then) if kind == "task" else Failure(f"{reason}; {then}")


def is_behind(checkout: Path, path: str) -> bool:
    """Whether path is a submodule that git submodule update brings to its pin, losing nothing."""
    gitdir = layout.gitdir_of(checkout / path)
    if gitdir is None or gitdir == checkout / path / ".git":
        return False
    return not uncommitted_lines(checkout / path) and not holds_alone(gitdir, "HEAD")


def unlock_step(primary: str | Path, target: str | Path, admin: Path | None) -> str:
    """The refusal of the worktree at target, which git holds locked.
    admin: git's record of it, which holds the lock's reason."""
    reason = layout.lock_reason(admin) if admin is not None else ""
    said = f' (reason: "{style.escaped(reason)}")' if reason else ""
    return (
        f"the worktree {target} is locked{said}; wait until it is unlocked, or ask the user to run "
        f"`git -C {shlex.quote(str(primary))} worktree unlock {shlex.quote(str(target))}`"
    )


def task_commit(ws: layout.Workspace, repo: str, feature: str, task: layout.Task) -> str | None:
    """The newest commit on the first parents of feature in ws's repo,
    past the branch it merges into and its base (holding_refs), holding task's Task: trailer.
    Else, after a fetch, that commit of origin's feature where it makes the change of task's branch
    (is_own): this workspace's task commit whose local move failed.
    None where none is found or the repo lacks the branch."""
    primary = layout.path(ws, repo)
    if not has_ref(primary, f"refs/heads/{feature}"):
        return None
    refs = holding_refs(primary, repo, feature, None)[0]

    def held(remote: str | None = None) -> list[str]:
        commits = tracking.task_commits(ws, repo, refs, feature, remote, task)
        return [commit for _, commit, _ in commits]

    found = held()
    if found:
        return found[-1]
    branch, remote = task_branch(feature, task), f"refs/remotes/origin/{feature}"
    if not has_origin(primary) or not has_ref(primary, f"refs/heads/{branch}"):
        return None
    with contextlib.suppress(Failure):
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    if not has_ref(primary, remote):
        return None
    checkout = layout.path(ws, repo, feature, task)
    at = checkout if live_record(checkout) else primary
    found = [commit for commit in held(remote) if is_own(at, feature, branch, commit)]
    return found[-1] if found else None


def landed_commit(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task,
    merged: provider.Details | None = None,
) -> str | None:
    """The newest commit holding task's Task: trailer on feature, here or on origin,
    whoever made the commit.
    merged: the merged PR of feature, whose head alone counts.
    Fetches origin; raises Failure where the fetch fails."""
    primary, heads = layout.path(ws, repo), [f"refs/heads/{feature}"]
    if merged:
        history.fetch_head(ws, repo, merged)
        heads = [merged.sha]
    elif has_origin(primary):
        git("fetch", "-q", "--prune", "origin", cwd=primary)
        heads.append(f"refs/remotes/origin/{feature}")
    heads = [ref for ref in heads if has_ref(primary, ref)]
    if not heads:
        return None
    refs = [] if merged else holding_refs(primary, repo, feature, None)[0]
    log = tracking.task_log(primary, repo, "--first-parent", *heads, "--not", *refs)
    return next((commit for commit, _, tasks, _ in log if task in tasks), None)


def is_own(at: Path, feature: str, branch: str, commit: str) -> bool:
    """Whether a finish of branch here made commit: the record names it, whose files
    a commit hook may have changed, or it is the same change."""
    made = (branch_config(at, branch, BUILT_KEY) or "").partition(" ")[0]
    return commit == made or same_change(at, feature, branch, commit)


def same_change(at: Path, feature: str, branch: str, commit: str) -> bool:
    """Whether commit is what build makes of branch on commit's parent.
    at: the checkout whose files give the merge's attributes, the task's where it stands."""
    try:
        tree, conflicts = merged_task(at, feature, branch, f"{commit}^")[2:]
    except Failure:
        return False
    made, before = (git("rev-parse", f"{rev}^{{tree}}", cwd=at) for rev in (commit, f"{commit}^"))
    return not conflicts and tree == made != before
