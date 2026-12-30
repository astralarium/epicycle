"""Feature and task worktrees: adding, listing and removing them."""

from __future__ import annotations

import contextlib
import datetime
import itertools
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from . import body
from . import config
from . import fields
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
from .git import branch_config
from .git import default_base
from .git import default_branch
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import one_line
from .git import plain_commit
from .git import read_git
from .git import run_git
from .git import same_files
from .git import stale_base
from .git import task_branch
from .git import uncommitted_lines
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
    return gitdir is not None and layout.is_linked(gitdir) and layout.locked_as_peer(gitdir)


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


def fetch_upstream(primary: Path) -> None:
    """Fetches upstream and records the default branch its HEAD names now;
    this fetch of origin and each later one bring the records of the sends."""
    if has_origin(primary):
        workspace.keep_sends(primary)
    git("fetch", "-q", "--prune", config.UPSTREAM, cwd=primary)
    git("remote", "set-head", config.UPSTREAM, "--auto", cwd=primary)


def listed_base(
    ws: layout.Workspace, repo: str, name: str, ref: str, fetch: bool = False
) -> tuple[str, str]:
    """The base (its branch name, its ref) that work of repo merges and is reviewed against:
    upstream's default branch in place of origin's in a repo with an upstream
    (tracking.upstream_of), else the base given.
    fetch: fetches upstream first, where its branch is the base."""
    primary = layout.path(ws, repo)
    if (
        tracking.upstream_of(ws, repo) is None
        or ref != f"refs/remotes/origin/{name}"
        or name != default_branch("origin", cwd=primary)
    ):
        return name, ref
    if config.UPSTREAM not in git("remote", cwd=primary).splitlines():
        raise Failure(f"{primary} has no remote {config.UPSTREAM}; run `epc sync`")
    if fetch:
        fetch_upstream(primary)
    found = default_branch(config.UPSTREAM, cwd=primary)
    if not found:
        raise Failure(
            f"cannot read the default branch of the upstream of {primary}; run "
            f"`git -C {shlex.quote(str(primary))} remote set-head {config.UPSTREAM} --auto`"
        )
    named = f"{config.UPSTREAM}/{found}"
    if not has_ref(primary, f"refs/remotes/{named}"):
        raise Failure(
            f"the upstream of {repo} has no branch {found}, which its HEAD names as the default; "
            f"run `git -C {shlex.quote(str(primary))} remote set-head {config.UPSTREAM} --auto`, or "
            "name another base"
        )
    return named, f"refs/remotes/{named}"


def host_base(primary: Path, base: str) -> str:
    """The ref of base, a PR's or the one feature.change gives, as the host holds it."""
    own = f"refs/remotes/{base}"
    if base.startswith(f"{config.UPSTREAM}/") and has_ref(primary, own):
        return own
    return f"refs/remotes/origin/{base}"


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
    path = None
    for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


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
    if record is None or plan.target.exists() or not layout.locked_as_peer(record.admin):
        return
    check_submodules(ws, plan.repo, plan.target)
    git("worktree", "unlock", str(plan.target), cwd=plan.primary)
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
            from . import sync  # sync imports this module

            several = repo if len(ws.repos) > 1 else None
            default = sync.origin_default(primary)
            steps = workspace.work_branch_line(primary, primary, several, default)
        raise Failure(steps or f"{branch} of {repo} is checked out in {held}")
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


def user_locked(target: Path) -> bool:
    """Whether git holds the worktree at target locked, and not by epc."""
    admin = layout.gitdir_of(target)
    assert admin is not None
    return layout.Record(admin, target, target).user_locked


def adding(target: Path) -> str | None:
    """Names the live process, other than this one, that is still adding the worktree at target;
    None for no such process."""
    admin = layout.gitdir_of(target)
    reason = layout.lock_reason(admin) if admin is not None else ""
    if not reason.startswith(layout.UNFINISHED):
        return None
    pid = int(reason.rpartition(" ")[2])
    if pid == os.getpid() or not lock.alive(pid):
        return None
    return f"process {pid} is adding {target}"


def unfinished(primary: Path, target: Path) -> bool:
    """Whether target is a worktree a stopped run left for the next one to finish.
    Refuses one whose run is alive, and one whose files git has not all written:
    the index comes last."""
    busy = adding(target)
    if busy is not None:
        raise Failure(f"{busy}; once it ends, run the command again")
    admin = layout.gitdir_of(target)
    if admin is None or not layout.lock_reason(admin).startswith(layout.UNFINISHED):
        return False
    if not (admin / "index").exists():
        raise Failure(
            f"git did not finish writing the files of {target}; once no git process runs there, run "
            f"`git -C {shlex.quote(str(primary))} worktree remove -f -f {shlex.quote(str(target))}`, "
            "which deletes its files, then run the command again"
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
    reason = f"{layout.UNFINISHED} {os.getpid()}"
    branch = []
    if plan.branch is not None and plan.start is not None:
        branch = [plan.branch, plan.start]
    if plan.held:
        if not user_locked(plan.target):
            relock(plan.target, reason)
        if plan.branch is not None and is_peer(plan.target):
            made = ["--no-track", "-c", *branch] if branch else [plan.branch]
            git("switch", "-q", *made, cwd=plan.target)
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


def check_peer(target: Path) -> None:
    """Refuses a peer holding uncommitted changes or commits no branch holds."""
    if uncommitted_lines(target):
        raise uncommitted(target, "peer")
    if git("rev-list", "-1", "HEAD", "--not", "--branches", "--remotes", cwd=target):
        raise Failure(
            f"the peer {target} has commits that are on no branch; run "
            f"`git -C {shlex.quote(str(target))} branch <name>`"
        )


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


def add_all(ws: layout.Workspace, plans: Sequence[Plan], base: str | None = None) -> list[str]:
    """Creates each worktree and runs its setup, warning of a checkout that holds no check.
    base: the start of a new branch whose config holds none.
    A failing setup keeps its worktree.
    A failed creation stops, and leaves the worktrees on a branch unfinished:
    a rerun, which passes over a finished one, then adds the peers left.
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
            failed.append(
                f"{error}; the worktree stays: fix the failure, then run the setup there again"
            )
        else:
            if plan.branch is not None and not commands.holds_check:
                config.warn_no_check("epc", plan.repo, plan.target)
        if plan.branch is None:
            relock(plan.target, layout.PEER_LOCK)
    else:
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


def add_task(ws: layout.Workspace, repo: str, feature: str, task: str) -> list[str]:
    """A finished task worktree already on its branch stays.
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
    return add_all(ws, plans + peer_plans, feature)


def held_elsewhere(primary: Path, branch: str, at: Path) -> str | None:
    """The linked worktree, outside at, where git records branch; None where there is none."""
    held = checked_out(primary, branch)
    if held is None or os.path.realpath(held) in map(os.path.realpath, (primary, at)):
        return None
    return held


def switch_by_user(at: str | Path, branch: str) -> str:
    return f"ask the user to run `git -C {shlex.quote(str(at))} switch {shlex.quote(branch)}`"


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
        raise Failure(
            f"{held} has {feature} checked out in place of {back}; {switch_by_user(held, back)}"
        )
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
        raise Failure(f"{at} has {held} checked out in place of {feature}; {switch}")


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
        failed += add_all(ws, [plan for plan in plans if not gone_at(ws, plan.repo, plan.target)])
    return failed


def add_peers(root: str | Path, repo: str) -> int:
    failed = fill_peers(config.load_workspace(root), [repo])
    if failed:
        raise Failure("; ".join(failed))
    return 0


class Listed:
    """A worktree as `git worktree list --porcelain` gives it, a folder deleted by hand included.

    path    real path
    branch  branch; None where detached
    head    HEAD commit
    locked  whether git holds it locked
    peer    whether the lock holds a peer's reason
    kit     whether the lock is epc's: a peer's or an unfinished worktree's
    """

    def __init__(self, entry: dict[str, str]) -> None:
        self.path = os.path.realpath(entry["worktree"])
        self.branch = entry["branch"].removeprefix("refs/heads/") if "branch" in entry else None
        self.head, self.locked = entry.get("HEAD"), "locked" in entry
        reason = entry.get("locked", "")
        self.peer = layout.peer_lock(reason, self.branch is None)
        self.kit = self.peer or reason.startswith(layout.UNFINISHED)


def worktrees(primary: str | Path) -> list[Listed]:
    out, entry = [], {}
    for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines() + [""]:
        if not line:
            if entry:
                out.append(Listed(entry))
            entry = {}
            continue
        key, _, value = line.partition(" ")
        entry[key] = value
    return out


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
    status   its uncommitted changes, as uncommitted_lines gives them
    peer     whether it is a peer
    force    whether its uncommitted changes go with it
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


def has_origin(primary: str | Path) -> bool:
    return (
        subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=primary,
            capture_output=True,
            env=config.project_env(),
        ).returncode
        == 0
    )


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


def check_unlocked(ws: layout.Workspace, repo: str, target: Path, found: Listed) -> None:
    """Refuses the worktree found, at target, where the user locked it."""
    if found.locked and not found.kit:
        record = gone_at(ws, repo, target)
        admin = record.admin if record else layout.gitdir_of(target)
        raise Failure(unlock_step(layout.path(ws, repo), target, admin))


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
) -> Removal | None:
    """None where the folder holds none and no task branch of it stands.
    listed: the Listed of each worktree of repo.
    fetch: fetch origin before a feature's test.
    remote_base: as for holding_refs.
    squashed: the commits whose changes are known to stand elsewhere (check_late);
    a task's HEAD or branch at one skips its test.
    ended: the states, merged and closed (unmerged), in which the last PR of a feature
    lets the commits its head holds go; none asks the host for no PR.
    Refuses a worktree git records in another case, one holding another branch,
    uncommitted changes, a lock of the user's,
    commits only a submodule's repo in it holds, or an unfinished worktree whose run is alive.
    Refuses a peer holding commits no branch holds.
    Refuses a feature whose HEAD or branch holds commits outside origin's default branch
    and its base and past the head of such a PR.
    Refuses a task whose HEAD sits outside its feature branch:
    a squash leaves its branch unmerged."""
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
    if found.branch is not None and found.branch != branch:
        raise Failure(f"{target} has {found.branch} checked out in place of {branch}")
    if found.path != at:
        raise Failure(f"git records the worktree {target} as {found.path}; use that spelling")
    check_whole(target)
    present = target.is_dir()
    if present:
        unfinished(primary, target)
    check_unlocked(ws, repo, target, found)
    if present and uncommitted_lines(target):
        raise uncommitted(target, "peer" if found.peer else "feature" if task is None else "task")
    if found.peer:
        if present:
            check_peer(target)
        check_submodules(ws, repo, target)
        return Removal(repo, primary, target, None, found.head, peer=True)
    if task is None and fetch and has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
            if tracking.upstream_of(ws, repo) is not None:
                fetch_upstream(primary)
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
            known = grafts(ws, repo, *revs, *refs)
            brought = ending_pull(ws, repo, branch, revs[-1])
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
        with replacing(primary, known) as env:
            late = commits_outside(primary, target, found.head, branch, tip, refs, env)
        if late and (merged or pull is None):
            kept = "the folder" if present else "the branch"
            why = f"{kept} stays until they are merged"
            if brought:
                why = ended_reason(branch, brought)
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
    check_submodules(ws, repo, target)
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
        fetch_head(ws, repo, merged)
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
        fetch_head(ws, repo, pull)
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
    return f"{merged}; {NEW_BRANCH}", False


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


def shown(*args: str, cwd: str | Path, echo: bool, env: dict[str, str] | None = None) -> str:
    """echo: prints the command first, as one to run anywhere.
    env: variables added to git's environment.
    A failing git raises Failure with its stderr, else its stdout, where git names a conflict."""
    command = shlex.join(["git", "-C", str(cwd), *args])
    if echo:
        print(command)
        sys.stdout.flush()
    run = run_git(args, cwd, env, errors="replace")
    if run.returncode != 0:
        raise Failure(f"{command}: {one_line(run.stderr) or one_line(run.stdout)}")
    return run.stdout.strip()


def in_use(
    ws: layout.Workspace, repo: str, branch: str, again: str, own: Path | None = None
) -> str | None:
    """Why branch must stay, naming again as the command to run once it need not:
    a worktree other than own has it checked out, or rebases or bisects it.
    git tells by refusing a fetch into branch, tried without writing or leaving primary,
    whatever the user's config says of submodules and protocols."""
    primary, ref = layout.path(ws, repo), f"refs/heads/{branch}"
    options = ("-q", "--dry-run", "--no-write-fetch-head", "--no-tags", "--no-auto-gc")
    args = ("fetch", *options, "--no-recurse-submodules", ".", f"{ref}:{ref}")
    run = run_git(args, primary, {"GIT_ALLOW_PROTOCOL": "file"})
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


def drop(ws: layout.Workspace, removal: Removal, rerun: str, echo: bool = False) -> None:
    """Refuses a worktree whose HEAD, branch, uncommitted changes or submodules' commits
    are no longer those judged.
    echo prints each git command."""
    primary, target, branch = removal.primary, removal.target, removal.branch
    at = os.path.realpath(target)
    entry = next((entry for entry in worktrees(primary) if entry.path == at), None)
    head = entry.head if entry else removal.head
    tip = tip_of(primary, branch) if branch else None
    status = uncommitted_lines(target) if target.is_dir() else removal.status
    alone, forced = submodules_alone(ws, removal.repo, target)
    changed = [f"its HEAD is now at {head[:12]}"] if head and head != removal.head else []
    if tip and tip != removal.tip:
        changed.append(f"{branch} is now at {tip[:12]}")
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
    if entry and entry.kit:
        shown("worktree", "unlock", str(target), cwd=primary, echo=echo)
    force = ["--force"] if removal.force or forced else []
    if entry or os.path.lexists(target):
        try:
            shown("worktree", "remove", *force, str(target), cwd=primary, echo=echo)
        except Failure:
            # Another command may have removed it meanwhile.
            if os.path.lexists(target) or any(entry.path == at for entry in worktrees(primary)):
                raise
    if branch and removal.tip:
        by_hand = f"git -C {shlex.quote(str(primary))} branch -D {shlex.quote(branch)}"
        again = rerun if removal.force else by_hand
        delete_branch(ws, removal.repo, branch, removal.tip, again, echo)


def remove_all(
    ws: layout.Workspace, removals: Iterable[Removal], rerun: str, echo: bool = False
) -> list[str]:
    """A failing teardown keeps its worktree; rerun removes it.
    echo prints each git command.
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
            workspace.teardown(ws, plan.repo, plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix the failure, then run `{rerun}` again")
            continue
        try:
            drop(ws, plan, rerun, echo)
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


def ending(
    ws: layout.Workspace, repo: str, feature: str, rerun: str, task: str | None = None
) -> Ending:
    """Uncommitted and unfinished work is dropped.
    Covers each task folder holding a worktree of repo other than a peer, with its peers,
    and repo's feature worktree, with the feature folder's peers
    where no other repo's feature worktree stays there.
    The branches are the task branches of feature and its feature branch.
    With task, covers only that task's folder and branch.
    Refuses a worktree of repo, or of one of those task folders other than a peer,
    holding another branch than its own, a branch another worktree uses,
    and commits only a submodule's repo in a worktree holds.
    rerun: the command to run again."""
    listed = all_worktrees(ws)
    primaries = {name: layout.path(ws, name) for name in listed}
    refusals = []

    def held(name: str, task: str | None) -> Removal | None:
        target = layout.path(ws, name, feature, task)
        found = next(
            (entry for entry in listed[name] if entry.path == os.path.realpath(target)), None
        )
        if found is None:
            return None
        check_whole(target)
        try:
            unfinished(primaries[name], target)
        except Failure as error:
            refusals.append(str(error))
        present = target.is_dir()
        status = uncommitted_lines(target) if present else ()
        refusals.extend(submodules_alone(ws, name, target)[0])
        judged = Removal(
            name, primaries[name], target, None, found.head, None, status, found.peer, force=True
        )
        if found.peer:
            return judged
        branch = feature if task is None else task_branch(feature, task)
        if found.branch in (None, branch):
            return judged._replace(branch=branch, tip=tip_of(primaries[name], branch))
        # Of a folder that is gone only the record goes: another branch it recorded stays.
        if present and (name == repo or task is not None):
            switch = f"`git -C {shlex.quote(str(target))} switch {shlex.quote(branch)}`"
            who = "" if task is not None else "ask the user to "
            refusals.append(
                f"{target} has {found.branch} checked out in place of {branch}; {who}run {switch}, then run `{rerun}`"
            )
        return judged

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
        in_feature = [found for found in (held(name, None) for name in listed) if found]
        stays = any(
            not found.peer and found.repo != repo and found.target.is_dir() for found in in_feature
        )
        folders.append(
            (
                layout.path(ws, repo, feature).parent,
                None,
                [found for found in in_feature if found.repo == repo or found.peer and not stays],
            )
        )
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
    refusals += [said for said in used if said]
    if refusals:
        raise Failure("; ".join(refusals))
    return folders, branches


def end(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    dropping: Ending,
    rerun: str,
) -> list[str]:
    """Removes what ending judged.
    A task folder's peers go first.
    A failing teardown keeps its worktree; a kept peer keeps the other worktrees of its task folder,
    so rerun finds the folder.
    Returns the failures."""
    failed = []
    folders, branches = dropping
    for folder, held, removals in folders:
        if held is None:
            failed += remove_all(ws, removals, rerun)
        else:
            kept = remove_all(ws, [removal for removal in removals if removal.peer], rerun)
            failed += kept or remove_all(
                ws, [removal for removal in removals if not removal.peer], rerun
            )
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
    """Judges as ending does, and refuses a peer or feature worktree holding uncommitted changes
    the user holds."""
    dropping = ending(ws, repo, feature, rerun, task)
    kept = [
        str(uncommitted(found.target, "peer" if found.peer else "feature"))
        for _, held, removals in dropping[0]
        for found in removals
        if (found.peer or held is None) and found.status
    ]
    if kept:
        raise Failure("; ".join(kept))
    return dropping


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


def remove(names: list[str], cwd: str | Path | None = None) -> int:
    """Every refusal, of every branch, comes before any worktree is removed;
    a failing teardown keeps its worktree and exits 1.
    A task not yet finished has its line set back to Planned (replan)."""
    ws = load(cwd)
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
            found = removal(ws, repo, branch, task, listed[repo], squashed=squashed, ended=ended)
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
    listed = all_worktrees(ws)
    refusals, folders = [], []
    for branch in dict.fromkeys(branches):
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
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=config.project_env())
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


def uncommitted(checkout: Path, kind: str) -> Failure:
    """kind: peer, feature or task."""
    fix = {
        "peer": "ask the user to discard",
        "feature": "ask the user to move or discard",
        "task": "commit or discard",
    }[kind]
    lines = uncommitted_lines(checkout)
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
        fetch_head(ws, repo, merged)
        heads = [merged.sha]
    elif has_origin(primary):
        git("fetch", "-q", "--no-recurse-submodules", "--prune", "origin", cwd=primary)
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


class Unread(Failure):
    """The host, an origin or a base went unread; a rerun may succeed.
    cause: what went unread and why.
    error: the host's, None for an origin.
    rerun: the command to run again; empty where cause says what to do, or nothing does."""

    def __init__(
        self, cause: str, error: provider.HostError | None = None, rerun: str = ""
    ) -> None:
        super().__init__(f"{cause}; run `{rerun}` again" if rerun else cause)
        self.cause, self.error, self.rerun = cause, error, rerun


# git reads replacement refs under here only where replacing names a folder of it.
GRAFTS = "refs/epicycle/grafts/"
REPLACINGS = itertools.count()
DAY = 86400


def known_parents(primary: Path, commits: Sequence[str]) -> dict[str, list[str]]:
    """commit -> its parents, for each of commits that the primary holds."""
    if not commits:
        return {}
    args = ("--no-walk", "--parents", "--ignore-missing")
    lines = git("rev-list", *args, *commits, cwd=primary).splitlines()
    return {commit: parents for commit, *parents in map(str.split, lines)}


def single_parents(primary: Path, commits: Sequence[str], held: Sequence[str]) -> dict[str, str]:
    """commit -> its parent, for each of commits that has one and that a ref of held holds."""
    known = known_parents(primary, commits)
    single = {commit: parents[0] for commit, parents in known.items() if len(parents) == 1}
    if not single:
        return {}
    unheld = set(git("rev-list", *single, "--not", *held, cwd=primary).split())
    return {commit: parent for commit, parent in single.items() if commit not in unheld}


class Past(NamedTuple):
    """The commits past a ref that some starts hold."""

    times: dict[str, int]  # commit -> its time
    parents: dict[str, list[str]]  # commit -> the commits it holds directly

    def held(self, starts: Iterable[str]) -> set[str]:
        """The commits that starts, some of its own, hold."""
        out: set[str] = set()
        ahead = list(starts)
        while ahead:
            commit = ahead.pop()
            if commit in self.parents and commit not in out:
                out.add(commit)
                ahead += self.parents[commit]
        return out


def commits_past(primary: Path, starts: Sequence[str], ref: str, known: Sequence[Graft]) -> Past:
    """The Past of ref for starts, commits; a holder of a commit of known, the grafts,
    holds its parents there too."""
    log = git(
        "log", "--no-show-signature", "--format=%H %ct %P", *starts, "--not", ref, cwd=primary
    )
    past = Past({}, {})
    for commit, time, *parents in map(str.split, log.splitlines()):
        past.times[commit], past.parents[commit] = int(time), parents
    for graft in known:
        if graft.commit in past.parents:
            past.parents[graft.commit] += graft.parents
    return past


class Merged(NamedTuple):
    """Where the merged PRs of a repo are read."""

    session: provider.Session
    own: str  # owner/repo
    default: str
    ref: str  # the default branch in the primary, as listed_base gives it

    def pulls(self, primary: Path, oldest: int) -> list[provider.Details]:
        """The PRs merged into any branch since oldest, the time of a commit they hold."""
        # A day's margin for the clock that dated the commit.
        since = datetime.datetime.fromtimestamp(oldest - DAY, datetime.timezone.utc)
        tip = git("rev-parse", f"refs/remotes/origin/{self.default}", cwd=primary)
        return self.session.merged_pulls(self.own, tip, since.strftime(provider.STAMP))


def merged_of(ws: layout.Workspace, repo: str) -> Merged | None:
    """None without an origin that a provider serves,
    or where the primary never fetched the default branch. Raises HostError."""
    primary = layout.path(ws, repo)
    host, own = tracking.served(ws, repo)
    if host is None or not has_origin(primary):
        return None
    session = provider.session_of(host, ws.root)
    default = default_branch("origin", cwd=primary) or session.default_branch(own)
    ref = f"refs/remotes/origin/{default}"
    if not has_ref(primary, ref):
        return None
    # Without a copy of upstream, origin's branch tells what it can.
    with contextlib.suppress(Failure):
        ref = listed_base(ws, repo, default, ref)[1]
    return Merged(session, own, default, ref)


def commit_times(primary: Path, *args: str) -> dict[str, int]:
    """commit -> its time, for each commit git log lists for args, in git's order."""
    log = git("log", "--no-show-signature", "--format=%H %ct", *args, cwd=primary)
    return {commit: int(time) for commit, time in map(str.split, log.splitlines())}


class Graft(NamedTuple):
    """A commit that holds the work of others it lacks as parents, as grafts finds it:
    a merged PR's last commit on its base, or a send."""

    commit: str
    # To read the commit with: its own, then those whose work it holds.
    parents: list[str]
    merged: bool = True  # False for a send


def fetch_heads(
    primary: Path, repo: str, pulls: Sequence[provider.Details], remote: str = "origin"
) -> None:
    """Fetches the heads of pulls, PRs of remote, that the primary lacks,
    raising Unread where that fails."""
    known = known_parents(primary, [pull.sha for pull in pulls])
    missing = [f"pull/{pull.number}/head" for pull in pulls if pull.sha not in known]
    if missing:
        try:
            git("fetch", "-q", "--no-write-fetch-head", remote, *missing, cwd=primary)
        except Failure as error:
            raise Unread(f"cannot read {remote} of {repo}: {error}") from None


def fetch_head(ws: layout.Workspace, repo: str, pull: provider.Details) -> None:
    """fetch_heads for pull, a PR of origin's or of upstream's."""
    own = tracking.served(ws, repo)[1]
    remote = "origin" if pull.repo.lower() == own.lower() else config.UPSTREAM
    fetch_heads(layout.path(ws, repo), repo, [pull], remote)


def grafts(ws: layout.Workspace, repo: str, *sides: str) -> list[Graft]:
    """What a merge of sides must know: each PR squashed or rebased into its base and,
    with an upstream, each send and each feature's merged upstream PR,
    where sides hold, past the default branch, the graft's commit or one that it brought.
    A side that holds the commit counts as holding what it brought, as after a merge commit.
    Fetches each PR's head the primary lacks, raising Unread where that fails for one of origin.
    A side naming no commit is left out.
    None where merged_of finds no merged PRs to read. Raises HostError and Failure."""
    primary = layout.path(ws, repo)
    named = [
        read_git("rev-parse", "-q", "--verify", f"{side}^{{commit}}", cwd=primary) for side in sides
    ]
    known = [commit for commit in named if commit]
    merged = merged_of(ws, repo) if known else None
    if merged is None:
        return []
    found: list[Graft] = []
    branches: dict[str, list[str]] = {}
    if tracking.upstream_of(ws, repo) is not None:
        found, branches = send_grafts(primary), sent_branches(primary)
    # The commits whose history is searched for merged PRs.
    roots = [*known, *itertools.chain(*branches.values())]
    taken: set[int] = set()
    while True:
        brought = [commit for graft in found for commit in graft.parents[1:]]
        past = commits_past(primary, [*roots, *brought], merged.ref, found)
        held = past.held(known)
        if not held:
            return []
        # A PR's head may hold older commits than the sides do, so each round reads from the oldest.
        pulls = [
            pull
            for pull in merged.pulls(primary, min(past.times[commit] for commit in held))
            if pull.merge_commit_sha not in ("", pull.sha) and pull.number not in taken
        ]
        merges = [pull.merge_commit_sha for pull in pulls]
        parents = single_parents(primary, merges, [*roots, *brought])
        pulls = [pull for pull in pulls if pull.merge_commit_sha in parents]
        fetch_heads(primary, repo, pulls)
        taken.update(pull.number for pull in pulls)
        new = [
            Graft(pull.merge_commit_sha, [parents[pull.merge_commit_sha], pull.sha])
            for pull in pulls
        ]
        for branch in [name for name, tips in branches.items() if held & past.held(tips)]:
            new += upstream_grafts(ws, repo, merged, branch, branches.pop(branch)[0])
        if not new:
            break
        found += new
    return [graft for graft in found if held & {graft.commit, *past.held(graft.parents[1:])}]


def records(primary: Path, *held: str) -> dict[str, str]:
    """send -> the commit of the feature sent with it, for each send recorded under workspace.SENT.
    held: options of git for-each-ref on the commits sent."""
    form = "--format=%(refname:lstrip=3) %(objectname)"
    rows = git("for-each-ref", form, *held, workspace.SENT, cwd=primary).splitlines()
    return dict(map(str.split, rows))


def sends(primary: Path, feature: str, tip: str, ref: str) -> list[tuple[str, str]]:
    """(send, the commit of feature sent with it) for each recorded send of feature in tip,
    oldest first. tip: a commit of the send branch;
    ref: the default branch, as it was before a merge of tip."""
    known = records(primary, f"--merged={feature}")
    if not known:
        return []
    held = git("rev-list", "--topo-order", "--reverse", tip, "--not", ref, cwd=primary).split()
    return [(commit, known[commit]) for commit in held if commit in known]


def last_sent(primary: Path, feature: str, tip: str, ref: str) -> str | None:
    """The newest commit of feature whose work tip, a commit of its send branch, holds;
    None where tip holds none. ref: as for sends."""
    last = next((commit for _, commit in reversed(sends(primary, feature, tip, ref))), None)
    while held := read_git("merge-base", feature, tip, cwd=primary):
        if is_ancestor(primary, held, ref):
            break
        merge = landing(primary, held, feature)
        # A merge of the send branch into the feature that brought nothing else is no new work.
        if same_files(primary, merge, held):
            return last if last and is_ancestor(primary, merge, last) else merge
        feature, tip = f"{merge}^1", held
    return last


def unmerged_sends(primary: Path, feature: str, tip: str, ref: str) -> list[str]:
    """The commits of tip, a send branch, that feature lacks and that are no send of it,
    such as a maintainer's, oldest first. ref: as for sends."""
    lacked = git("rev-list", "--reverse", tip, "--not", feature, ref, cwd=primary).split()
    sent = dict(sends(primary, feature, tip, ref)) if lacked else {}
    return [
        commit
        for commit in lacked
        # git lists a commit that feature holds where the dates mislead it.
        if commit not in sent and not is_ancestor(primary, commit, feature)
    ]


def feature_heads(primary: Path, branch: str = "") -> dict[str, str]:
    """branch -> its newest commit, here or on origin, for each branch but tasks' and sends'.
    branch: the one to read; all by default."""
    form = "--format=%(objectname) %(refname)"
    out: dict[str, str] = {}
    for prefix in ("refs/remotes/origin/", "refs/heads/"):
        for row in git("for-each-ref", form, f"{prefix}{branch}", cwd=primary).splitlines():
            commit, _, ref = row.partition(" ")
            name = ref.removeprefix(prefix)
            if name == "HEAD" or name.startswith(("task/", tracking.sent_branch(""))):
                continue
            if name not in out or is_ancestor(primary, out[name], commit):
                out[name] = commit
    return out


def merged_sends(
    ws: layout.Workspace, repo: str, branch: str, pulls: Sequence[provider.Details]
) -> list[provider.Details]:
    """Those of pulls, upstream PRs of branch, that merged, their heads fetched;
    without each, with a note, where that fails."""
    out = []
    for pull in pulls:
        if pull.state == "merged":
            try:
                fetch_heads(layout.path(ws, repo), repo, [pull], config.UPSTREAM)
                out.append(pull)
            except Unread as error:
                tracking.note_unread(repo, branch, error)
    return out


def sent_range(primary: Path, pull: provider.Details, tip: str) -> tuple[str, str]:
    """(the newest commit of the branch at tip that pull, its merged upstream PR, can have sent;
    the ref to judge the sends of pull against)."""
    merge = pull.merge_commit_sha
    if merge == pull.sha:  # Pushed as it is: the sends are the default branch's own commits.
        return tip, git("merge-base", tip, merge, cwd=primary)
    if is_ancestor(primary, merge, tip):
        # What holds the merge came after it.
        after = git("rev-list", "--ancestry-path", f"{merge}..{tip}", cwd=primary).split()
        line = git("rev-list", "--first-parent", tip, cwd=primary).split()
        tip = next(commit for commit in line if commit not in {merge, *after})
    return tip, f"{merge}^1"


def holds_changes(primary: Path, head: str, commit: str, older: Sequence[str]) -> bool:
    """Whether head has the changes of commit, a commit of a feature, under any history:
    a merge of commit into head changes no file.
    older: the commits of the feature sent before it."""
    starts = git("merge-base", "--all", head, commit, cwd=primary).split()
    # The merge from git's own base shows nothing of a file that an older send added
    # and commit removed.
    bases: list[str | None] = [None]
    for sent in older:
        base = sent
        for start in starts:
            base = plain_commit(primary, merge_tree(primary, base, start)[0], base, start)
        bases.append(base)
    kept = git("rev-parse", f"{head}^{{tree}}", cwd=primary), []
    return all(merge_tree(primary, head, commit, base=base) == kept for base in bases)


def sent_since(primary: Path, tip: str, pull: provider.Details, ref: str) -> tuple[str, str]:
    """sent_range where pull merged into ref, the default branch; else (tip, ref):
    another branch of upstream can lack commits of the default one, which are no sends."""
    merge = pull.merge_commit_sha
    if pull.state == "merged" and has_commit(primary, merge) and is_ancestor(primary, merge, ref):
        return sent_range(primary, pull, tip)
    return tip, ref


def sent_before(primary: Path, tip: str, pull: provider.Details, ref: str) -> list[str]:
    """The commits sent of the branch at tip, newest first, made before pull,
    its merged upstream PR, closed: a later one is of a new branch with the name.
    ref: the default branch."""
    if pull.state != "merged" or not pull.closed:
        return []
    tip, ref = sent_since(primary, tip, pull, ref)
    own = {*records(primary, f"--merged={tip}", f"--no-merged={ref}").values()}
    times = commit_times(primary, "--topo-order", tip, "--not", ref) if own else {}
    closed = datetime.datetime.strptime(pull.closed, provider.STAMP)
    until = closed.replace(tzinfo=datetime.timezone.utc).timestamp()
    return [commit for commit, made in times.items() if commit in own and made <= until]


def sent_into(primary: Path, tip: str, pull: provider.Details, ref: str) -> str | None:
    """The last commit of the branch at tip sent into pull, its upstream PR,
    that the PR's head holds, by history or, once merged, by its changes (holds_changes);
    None where it holds none. ref: the default branch."""
    feature, start = sent_since(primary, tip, pull, ref)
    last = last_sent(primary, feature, pull.sha, start)
    sent = sent_before(primary, tip, pull, ref)
    # Somebody may have rewritten the send branch.
    for at, commit in enumerate(sent, 1):
        if last and is_ancestor(primary, commit, last):
            break
        if holds_changes(primary, pull.sha, commit, sent[at:]):
            return commit
    return last


def sent_commit(ws: layout.Workspace, repo: str, branch: str, pull: provider.Details) -> str | None:
    """sent_into for branch as the primary has it; None where the primary cannot tell."""
    primary = layout.path(ws, repo)
    if not (primary / ".git").exists() or not (tip := feature_heads(primary, branch).get(branch)):
        return None
    try:
        ref = listed_base(ws, repo, *default_base(primary, repo))[1]
        fetch_heads(primary, repo, [pull], config.UPSTREAM)
        return sent_into(primary, tip, pull, ref)
    except Failure as error:
        tracking.note_unread(repo, branch, error)
        return None


def past_sends(ws: layout.Workspace, repo: str, branch: str, pull: provider.Details) -> list[str]:
    """The commits of branch's own line, oldest first, that pull, its merged PR
    as tracking.branch_pulls gives it, did not bring upstream."""
    primary = layout.path(ws, repo)
    ref = listed_base(ws, repo, *default_base(primary, repo))[1]
    refs = [f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"]
    held = [found for found in refs if has_ref(primary, found)]
    if not held:
        return []
    brought = [pull.sha] if has_commit(primary, pull.sha) else []
    args = ("--first-parent", "--reverse", *held, "--not", ref, *brought)
    return git("rev-list", *args, cwd=primary).split()


def send_grafts(primary: Path) -> list[Graft]:
    """Each recorded send, to read as a merge of the commit sent."""
    sent = records(primary)
    parents = known_parents(primary, list(sent))
    return [Graft(send, [*own, sent[send]], merged=False) for send, own in parents.items()]


def sent_branches(primary: Path) -> dict[str, list[str]]:
    """branch -> its commit as feature_heads gives it, then its send branch's where it has one."""
    folder = f"refs/remotes/origin/{tracking.sent_branch('')}"
    rows = git("for-each-ref", "--format=%(objectname) %(refname)", folder, cwd=primary)
    tips = {ref.removeprefix(folder): commit for commit, ref in map(str.split, rows.splitlines())}
    return {
        branch: [head, *([tips[branch]] if branch in tips else [])]
        for branch, head in feature_heads(primary).items()
    }


def upstream_grafts(
    ws: layout.Workspace, repo: str, merged: Merged, branch: str, head: str
) -> list[Graft]:
    """The merge of each merged upstream PR of branch, whose commit is head:
    it brought the PR's head and the last commit sent into it.
    Leaves out a merge that the primary lacks."""
    primary, out = layout.path(ws, repo), []
    listed = tracking.sent_pulls(merged.session, ws, repo, branch) or []
    pulls = [pull for pull in listed if has_commit(primary, pull.merge_commit_sha)]
    for pull in merged_sends(ws, repo, branch, pulls):
        merge = pull.merge_commit_sha
        (own,) = known_parents(primary, [merge]).values()
        last = sent_into(primary, head, pull, merged.ref)
        # A PR pushed as it is has its merge as its head, and the feature may hold that.
        brought = [
            commit
            for commit in (pull.sha, last)
            if commit and commit not in own and not is_ancestor(primary, merge, commit)
        ]
        out.append(Graft(merge, [*own, *brought]))
    return out


NEW_BRANCH = (
    "bring reverted work back with the Revert button of the PR that reverted it, "
    "and put other work on a new branch: run `epc feature start <branch> --title <title>`"
)


def oldest_own(primary: Path, tip: str, ref: str) -> int | None:
    """The time of the oldest commit of tip that a merged PR of its branch may have brought;
    None where tip is a commit of ref's own line, so that no PR brought one."""
    own = commit_times(primary, "--first-parent", ref)
    line = commit_times(primary, "--first-parent", tip)
    lacked = git("rev-list", "--count", "--first-parent", ref, "--not", tip, cwd=primary)
    # ref's newest own commit that tip holds: a PR merged later brought none of its history.
    fork = list(own)[int(lacked) :][:1]
    past = commit_times(primary, tip, *(["--not", *fork] if fork else []))
    times = [time for commit, time in {**line, **past}.items() if commit not in own]
    return min(times, default=None)


def landing(primary: Path, commit: str, ref: str) -> str:
    """The commit of ref's first-parent line that brought commit, one of ref's, into ref."""
    line, later = (
        git("rev-list", option, f"{commit}..{ref}", cwd=primary).split()
        for option in ("--first-parent", "--ancestry-path")
    )
    held = set(later)
    found = [entry for entry in line if entry in held]
    on_line = not found or git("rev-parse", f"{found[-1]}^1", cwd=primary) == commit
    return commit if on_line else found[-1]


def reached(
    primary: Path, repo: str, ref: str, pull: provider.Details, pulls: Sequence[provider.Details]
) -> str | None:
    """The landing of pull's merge in ref, itself or through the merge of its base's PR,
    one of pulls, any number of merges away; None where ref lacks it."""
    if is_ancestor(primary, pull.merge_commit_sha, ref):
        return landing(primary, pull.merge_commit_sha, ref)
    takers = [taker for taker in pulls if taker.head == pull.base and not taker.fork]
    fetch_heads(primary, repo, takers)
    for taker in takers:
        if is_ancestor(primary, pull.merge_commit_sha, taker.sha):
            if found := reached(primary, repo, ref, taker, pulls):
                return found
    return None


def holds_brought(primary: Path, tip: str, pull: provider.Details, landed: str) -> bool:
    """Whether tip holds a commit that pull brought to the default branch, in the commit landed.
    Where tip holds the merge too, any new branch does, so only its first-parent line counts."""
    merge = pull.merge_commit_sha
    before = (f"{merge}^1", f"{landed}^1")
    brought = git("rev-list", pull.sha, "--not", *before, cwd=primary).split()
    if is_ancestor(primary, merge, tip):
        return not commit_times(primary, "--first-parent", tip).keys().isdisjoint(brought)
    return set(brought) != set(git("rev-list", *brought, "--not", tip, cwd=primary).split())


def ending_pull(ws: layout.Workspace, repo: str, branch: str, tip: str) -> provider.Details | None:
    """The merged PR of branch that ended it: tip, its head, holds commits
    that the PR brought to the default branch, or that were sent before it merged,
    an upstream PR, whichever branch it merged into. The primary then holds the PR's head.
    An upstream PR's sha is the last commit it holds of those sent, else its own head.
    None for a branch that goes on. Raises HostError and Failure."""
    primary, merged = layout.path(ws, repo), merged_of(ws, repo)
    if merged is None or not has_commit(primary, tip):
        return None
    oldest = oldest_own(primary, tip, merged.ref)
    if oldest is None:
        return None
    pulls = merged.pulls(primary, oldest)
    for pull in pulls:
        # A push of the PR's own head is its merge: every branch cut from it holds that commit.
        if pull.head != branch or pull.fork or pull.merge_commit_sha in ("", pull.sha):
            continue
        if landed := reached(primary, repo, merged.ref, pull, pulls):
            fetch_heads(primary, repo, [pull])
            if holds_brought(primary, tip, pull, landed):
                return pull
    counted = tracking.read_sent(merged.session, ws, repo, branch)[1]
    for pull in merged_sends(ws, repo, branch, [counted] if counted else []):
        sent = sent_into(primary, tip, pull, merged.ref)
        # A PR that merged with other changes than those sent ends the branch too.
        if sent or sent_before(primary, tip, pull, merged.ref):
            return replace(pull, head=branch, fork=False, sha=sent or pull.sha)
    return None


def ended_reason(branch: str, pull: provider.Details, fix: str = NEW_BRANCH) -> str:
    return f"{branch} has the commits of {pull.reference}, its merged PR; {fix}"


def finished(
    ws: layout.Workspace, repo: str, branch: str, tip: str, fix: str = NEW_BRANCH
) -> str | None:
    """Why branch, at tip, takes no merge and goes into none, with fix (ending_pull);
    None for a branch that goes on. Raises HostError and Failure."""
    pull = ending_pull(ws, repo, branch, tip)
    return ended_reason(branch, pull, fix) if pull else None


def lasting_base(
    ws: layout.Workspace, repo: str, name: str, ref: str, fetch: bool = False
) -> tuple[str, str]:
    """The base (its branch name, its ref), a finished one giving way to the default branch;
    as listed_base gives it."""
    if finished(ws, repo, name, ref):
        name, ref = default_base(layout.path(ws, repo), repo)
    return listed_base(ws, repo, name, ref, fetch)


@contextlib.contextmanager
def replacing(primary: Path, known: list[Graft]) -> Generator[dict[str, str]]:
    """The variables under which git reads each of known (grafts) as a merge commit,
    for the span of the block; none for no grafts.
    The replacement refs sit in a folder of this process, gone with the block;
    the next block drops those a killed process left."""
    held = known_parents(primary, [graft.commit for graft in known])
    known = [graft for graft in known if held.get(graft.commit) != graft.parents]
    if not known:
        yield {}
        return
    for name in replacement_refs(primary, GRAFTS):
        pid = int(name.removeprefix(GRAFTS).split("-")[0])
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            git("update-ref", "-d", name, cwd=primary)
        except PermissionError:
            pass
    folder = f"{GRAFTS}{os.getpid()}-{next(REPLACINGS)}/"
    env = {"GIT_REPLACE_REF_BASE": folder}
    try:
        parents: dict[str, list[str]] = {}
        for graft in known:
            # Two PRs may share one merge commit: it takes both heads.
            named = parents.setdefault(graft.commit, [])
            named += [parent for parent in graft.parents if parent not in named]
        for commit, named in parents.items():
            shown("replace", "-f", "--graft", commit, *named, cwd=primary, echo=False, env=env)
        first = git("rev-list", "--parents", "-n", "1", known[0].commit, cwd=primary, env=env)
        if first.split()[1:] != parents[known[0].commit]:
            raise Failure(
                f"git ignores replacement refs in {primary}; unset GIT_NO_REPLACE_OBJECTS and "
                "core.useReplaceRefs"
            )
        yield env
    finally:
        for name in replacement_refs(primary, folder):
            git("update-ref", "-d", name, cwd=primary)


def replacement_refs(primary: Path, folder: str) -> list[str]:
    return git("for-each-ref", "--format=%(refname)", folder, cwd=primary).splitlines()


def stale(ws: layout.Workspace, repo: str, pull: provider.Details) -> bool:
    """Whether the base the host records for pull is stale (git.stale_base),
    a merged PR's commits counting as merged. Raises HostError and Failure."""
    primary = layout.path(ws, repo)
    sides = (pull.sha, f"refs/remotes/origin/{pull.base}", pull.base_sha)
    with replacing(primary, grafts(ws, repo, *sides)) as env:
        return stale_base(primary, pull.sha, pull.base, pull.base_sha, env=env)


def lacked_grafts(ws: layout.Workspace, repo: str, pull: provider.Details) -> list[str]:
    """The merges of PRs that the base of pull holds and its head lacks, oldest first,
    each of which brought the base a commit the head holds.
    None where the primary lacks the head or base.
    Raises HostError and Failure."""
    primary = layout.path(ws, repo)
    base = host_base(primary, pull.base)
    if not (has_commit(primary, pull.sha) and has_ref(primary, base)):
        return []
    known = grafts(ws, repo, pull.sha, base)
    merges = {graft.commit for graft in known if graft.merged}
    line = git("rev-list", "--topo-order", "--reverse", base, "--not", pull.sha, cwd=primary)
    # git lists a commit that the head holds where the dates mislead it.
    lacked = [
        commit
        for commit in line.split()
        if commit in merges and not is_ancestor(primary, commit, pull.sha)
    ]
    if not lacked:
        return []
    shared = (read_git("merge-base", "--all", pull.sha, base, cwd=primary) or "").split()
    with replacing(primary, known) as env:
        # What the head holds past the base as each merge left it.
        left = [
            git("rev-list", pull.sha, "--not", *shared, *lacked[:count], cwd=primary, env=env)
            for count in range(len(lacked) + 1)
        ]
    return [commit for commit, *held in zip(lacked, left, left[1:]) if held[0] != held[1]]
