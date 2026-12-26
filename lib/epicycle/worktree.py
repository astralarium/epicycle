"""Feature and task worktrees: adding, removing, finishing, merging and checking them."""

from __future__ import annotations

import contextlib
import datetime
import functools
import itertools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path
from types import FrameType
from types import FunctionType
from typing import Any
from typing import NamedTuple
from typing import TypeVar

from . import agent
from . import body
from . import commit_message
from . import config
from . import environment
from . import fields
from . import items
from . import launcher
from . import layout
from . import lock
from . import membership
from . import privacy
from . import provider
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
from .turn import ENDING
from .turn import MAP
from .turn import PYTHON
from .turn import CheckFailed
from .turn import TurnRefused
from .turn import commands_at
from .turn import refused
from .turn import run_check
from .turn import run_passing

BASE_COMMIT_KEY = "epicycleBaseCommit"
# Branch config key of a feature: the --peers choice its folder was made with; unset for every repo.
PEERS_KEY = "epicyclePeers"
NO_PEERS = "none"
# Branch config key of a feature: the head its check.pr passed on, which epc pr ready reads.
CHECKED_KEY = "epc-checked"
# Branch config key of a task: `<commit> <tip>`, the last task commit made
# and the commit of the task's branch that it was built from.
BUILT_KEY = "epicycleBuilt"
MERGE_TASK = "merge"
# The file in git's record of a task worktree that its finish locks.
FINISHING = "epicycle-finish.lock"
PUSH_TOKEN = "EPICYCLE_PUSH_TOKEN"
# git credential helper that gives the token in PUSH_TOKEN as the password.
HELPER = (
    f'!f() {{ if [ "$1" = get ]; then echo username=x-access-token; echo "password=${PUSH_TOKEN}"; fi; }}; '
    "f"
)
# The git options of a base merge and of the merge commands epc prints.
CONFLICT_STYLE = ("-c", "merge.conflictStyle=zdiff3")
# A switch of a task worktree that keeps ignored files and a submodule's own files.
SWITCH = ("switch", "-q", "--no-overwrite-ignore", "--no-recurse-submodules")
# A fast-forward of a feature worktree that keeps ignored files.
FOLLOW = ("merge", "-q", "--ff-only", "--no-overwrite-ignore")
# The features warn_unread named in this process.
WARNED: set[str] = set()
# What the steps of run_held return.
Value = TypeVar("Value")
# `HELD <lib> <payload>`: the steps of a finish, merge or PR check, as a process of the kit.
HELD = (
    "import sys; sys.path.insert(0, sys.argv[1]); from epicycle import worktree; "
    "sys.exit(worktree.held_main(sys.argv[2]))"
)
# The argv that runs HELD under MAP. No shell, which warns of a current directory that went.
HELD_ARGV = (PYTHON, "-I", "-c", MAP, PYTHON, "-I", "-B", "-c", HELD)


def is_peer(target: Path) -> bool:
    gitdir = layout.gitdir_of(target)
    return gitdir is not None and layout.is_linked(gitdir) and layout.locked_as_peer(gitdir)


def base_of(primary: str | Path, repo: str, ref: str) -> tuple[str, str]:
    """(branch name, revision to create a branch from) for ref in primary:
    a branch name or origin/<name>.
    Origin's default branch starts from origin's ref, since its local copy only fast-forwards.
    Any other branch starts from the local one, unless origin's ref holds it."""
    ref = ref.removeprefix("refs/heads/")
    ref = (
        "origin/" + ref[len("refs/remotes/origin/") :]
        if ref.startswith("refs/remotes/origin/")
        else ref
    )
    named = ref[len("origin/") :]
    if ref.startswith("origin/") and has_ref(primary, f"refs/remotes/origin/{named}"):
        return named, f"refs/remotes/origin/{named}"
    name, local, remote = ref, f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"
    held = [found for found in (local, remote) if has_ref(primary, found)]
    if not held:
        raise Failure(
            f"the base {ref} names no branch of {repo}: neither a local branch nor one of origin"
        )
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
            f"--repo takes repo names separated by commas; it holds an empty one: {','.join(repos)}"
        )
    if not repos:
        held = current_repo(ws, cwd)
        if held is None:
            raise Failure(
                f"takes --repo <name> outside a checkout of a workspace of several repos: "
                f"{', '.join(ws.repos) or 'none listed'}"
            )
        repos = [held]
    out = []
    for repo in dict.fromkeys(repos):
        if repo not in ws.repos:
            raise Failure(
                f"the workspace holds no repo {repo}; it holds {', '.join(ws.repos) or 'none'}"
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
            f"the workspace holds no repo {', '.join(unknown)}; it holds {', '.join(ws.repos)}"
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


def upstream_start(ws: layout.Workspace, repo: str) -> str:
    """Refuses a primary lacking the remote the workspace lists."""
    primary = layout.path(ws, repo)
    if config.UPSTREAM not in git("remote", cwd=primary).splitlines():
        raise Failure(
            f"{primary} lacks the remote {config.UPSTREAM} the workspace's {layout.CONFIG} lists for "
            f"{repo}; run `epc sync`"
        )
    git("fetch", "-q", "--prune", config.UPSTREAM, cwd=primary)
    found = default_branch(config.UPSTREAM, cwd=primary)
    if not found:
        raise Failure(
            f"cannot read the default branch of the upstream of {primary}; run "
            f"`git -C {shlex.quote(str(primary))} remote set-head {config.UPSTREAM} --auto`"
        )
    ref = f"refs/remotes/{config.UPSTREAM}/{found}"
    if not has_ref(primary, ref):
        raise Failure(
            f"the upstream of {repo} holds no branch {found}, the default branch its HEAD names; "
            f"run `git -C {shlex.quote(str(primary))} remote set-head {config.UPSTREAM} --auto`, or start "
            "from another base with --base <branch>"
        )
    return ref


def check_folder(ws: layout.Workspace, branch: str) -> None:
    """Refuses a feature whose branch takes no folder, or one workspace.folder_clash refuses."""
    another = "name the feature another branch"
    try:
        layout.folder(ws, branch)
    except layout.LayoutError as error:
        raise Failure(f"{error}; {another}")
    folders = [found.folder for found in layout.checkouts(ws) if found.folder is not None]
    found = workspace.folder_clash(ws.root, branch, folders)
    if found:
        raise Failure(f"the folder of {branch} clashes with {found[0]}; {another}")


def check_branch(branch: str, primary: Path) -> None:
    run = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        cwd=primary,
        capture_output=True,
        env=config.project_env(),
    )
    if run.returncode != 0:
        raise Failure(f"{branch!r} is no valid branch name")


def check_feature_name(branch: str) -> None:
    """Refuses a name outside `<type>/<rest>`, <type> a commit type.
    check_branch refuses an empty rest."""
    kind, slash, _ = branch.partition("/")
    if kind not in commit_message.TYPES or not slash:
        raise Failure(
            f"{branch} is no feature name; name it <type>/<slug>, the type one of "
            f"{', '.join(commit_message.TYPES)}"
        )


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


def feature_plan(
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str | None,
    based: tracking.Based,
    take: bool = False,
) -> Plan:
    """Fetches origin.
    A local branch resumes where its config holds a start commit, as add writes it.
    take takes another where origin's branch holds its commits, and records its start commit.
    Else add refuses it (taken_locally), but in its feature worktree or the primary checkout,
    where existing judges it.
    Its config takes the base on the feature issue's Base line,
    else base where the config holds none.
    A different held base is refused.
    A branch only origin holds takes take, or an Owner line naming this workspace's orchestrator,
    else it is refused (taken_on_origin):
    it starts at origin's branch and tracks it.
    Its config takes the base a new branch would, and the merge base with it as its start commit.
    A branch sharing no commit with that base is refused.
    A new branch starts from base, else the base on the issue's Base line,
    else origin's default branch;
    where that is origin's default branch in a repo listing upstream, it starts from upstream's.
    A new branch outside `<type>/<slug>` is refused, as is a base differing from the issue's line.
    based: the tracking.Based of the feature."""
    primary = layout.path(ws, repo)
    check_branch(branch, primary)
    target = layout.path(ws, repo, branch)
    issue_base = based.bases.get(repo)
    if base is not None:
        refusal = based.refusal(repo, base_of(primary, repo, base)[0])
        if refusal:
            raise Failure(refusal)
    local, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    if has_ref(primary, local):
        check_moved(ws, repo, branch)
        unstarted = branch_config(primary, branch, START_KEY) is None
        adopted = unstarted and take and origin_holds(primary, branch)
        if unstarted and not adopted and checked_out(primary, branch) is None:
            raise Failure(taken_locally(ws, repo, branch, based.rerun))
        plan = existing(ws, repo, branch, target)
        if base is None and issue_base is not None:
            plan.config[BASE_KEY] = issue_base
        elif base is not None:
            found, held = base_of(primary, repo, base)[0], branch_config(primary, branch, BASE_KEY)
            if held is not None and held != found:
                raise Failure(f"{branch} of {repo} holds the base {held}; a branch keeps its base")
            plan.config[BASE_KEY] = found
        if adopted:
            held = plan.config.get(BASE_KEY) or branch_config(primary, branch, BASE_KEY)
            ref = (base_of(primary, repo, held) if held else default_base(primary, repo))[1]
            plan.config[START_KEY] = workspace.start_commit(primary, local, ref)
        return plan
    if base is not None:
        found = base_of(primary, repo, base)
    elif issue_base is not None:
        found = base_of(primary, repo, issue_base)
    else:
        found = default_base(primary, repo)
    if has_ref(primary, remote):
        if not take and repo not in based.mine:
            raise Failure(taken_on_origin(ws, repo, branch, based))
        run = subprocess.run(
            ["git", "merge-base", remote, found[1]],
            cwd=primary,
            capture_output=True,
            text=True,
            env=config.project_env(),
        )
        if run.returncode != 0:
            raise Failure(
                f"origin/{branch} shares no commit with its base {found[0]}; run "
                f"`{take_command(ws, repo, branch, based=True)}`, naming the base it grew from"
            )
        start = run.stdout.strip()
        return Plan(
            repo,
            primary,
            target,
            branch,
            start=remote,
            track=True,
            config={
                BASE_KEY: found[0],
                START_KEY: start,
                "remote": "origin",
                "merge": f"refs/heads/{branch}",
            },
        )
    check_feature_name(branch)
    start_ref, source = found[1], None
    if (
        config.upstream(ws.repos[repo]) is not None
        and found[1] == f"refs/remotes/origin/{found[0]}"
        and found[0] == default_branch("origin", cwd=primary)
    ):
        start_ref = upstream_start(ws, repo)
        source = start_ref[len("refs/remotes/") :]
    start = git("rev-parse", start_ref, cwd=primary)
    return Plan(
        repo,
        primary,
        target,
        branch,
        start=start,
        config={BASE_KEY: found[0], START_KEY: start},
        source=source,
    )


def origin_holds(primary: Path, branch: str) -> bool:
    """Whether origin's branch holds every commit of the local one."""
    local, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    return has_ref(primary, remote) and is_ancestor(primary, local, remote)


def default_taken(primary: Path, repo: str, branch: str) -> str | None:
    """The refusal of origin's default branch, which is never named for a take or a removal."""
    if branch != default_branch("origin", cwd=primary):
        return None
    return f"{branch} is the default branch of {repo}; name another branch"


def taken_locally(ws: layout.Workspace, repo: str, branch: str, rerun: str) -> str:
    """The refusal of a local branch add did not start, checked out nowhere."""
    primary = layout.path(ws, repo)
    if refusal := default_taken(primary, repo, branch):
        return refusal
    held = f"{branch} of {repo} is a local branch epc did not start"
    if origin_holds(primary, branch):
        return (
            f"{held}, its commits all on origin; name another branch, or at the user's word run "
            f"`{take_command(ws, repo, branch)}`"
        )
    own = git(
        *("rev-list", "--count", f"refs/heads/{branch}"),
        *("--not", f"--exclude={branch}", "--branches", "--remotes"),
        cwd=primary,
    )
    delete = f"git -C {shlex.quote(str(primary))} branch -D {shlex.quote(branch)}"
    return (
        f"{held}, {own} of its commits on no other branch or remote; name another branch, or at "
        f"the user's word run `{delete}`, then `{rerun}`"
    )


def taken_on_origin(ws: layout.Workspace, repo: str, branch: str, based: tracking.Based) -> str:
    """The refusal of a branch origin holds, its ways on by its PRs and feature issue.
    An origin without a provider and an unanswered host leave their state out."""
    primary = layout.path(ws, repo)
    if refusal := default_taken(primary, repo, branch):
        return refusal
    take = f"run `{take_command(ws, repo, branch)}`"
    plain = f"{branch} exists on origin; name another branch, or at the user's word {take}"
    host, own = tracking.served(ws, repo)
    if host is None or repo in based.unread:
        return plain
    try:
        pulls = branch_pulls(ws, repo, branch)
    except provider.HostError:
        return plain
    tip, short, date = git(
        "log", "-1", "--format=%H%x00%h%x00%as", f"refs/remotes/origin/{branch}", cwd=primary
    ).split("\0")
    remove = f"delete the branch at {host.branch_page(own, branch)}, then run `{based.rerun}` again"
    opened = next((pull for pull in pulls if pull.state in ("open", "draft")), None)
    if opened is None and repo in based.found:
        opened = based.found[repo][1]
    merged = next((pull for pull in pulls if pull.state == "merged" and pull.sha == tip), None)
    closed = [pull for pull in pulls if pull.state == "closed"]
    if opened is not None:
        state, ways = f"{opened.reference} open", take
    elif merged is not None:
        state, ways = f"{merged.reference} merged", remove
    elif closed:
        newest = max(closed, key=lambda pull: (pull.created, pull.number))
        state, ways = f"{newest.reference} closed unmerged", f"{take}, or {remove}"
    else:
        state, ways = f"no PR for its last commit {short} of {date}", f"{take}, or {remove}"
    return f"{branch} exists on origin, {state}; name another branch, or at the user's word {ways}"


def branch_pulls(ws: layout.Workspace, repo: str, branch: str) -> list[provider.Details]:
    """The PRs of branch of ws's repo, in a repo listing upstream those into upstream too.
    Raises provider.HostError."""
    host, own = tracking.served(ws, repo)
    assert host is not None
    session = provider.session_of(host, ws.root)
    pulls = session.head_pulls(own, branch)
    listed = config.upstream(ws.repos[repo])
    upstream = provider.provider(listed)[1] if listed is not None else None
    if upstream is not None:
        pulls += session.head_pulls(upstream, branch, fork=own)
    return pulls


def add_steps(ws: layout.Workspace, repo: str, branch: str, add: str) -> list[str]:
    """The commands that run add, an `epc worktree add` of repo's branch, on a local branch:
    add alone where it takes the branch,
    else with --take where origin's branch holds its commits,
    else after recording the branch's start commit."""
    primary = layout.path(ws, repo)
    local = f"refs/heads/{branch}"
    if (
        not has_ref(primary, local)
        or branch_config(primary, branch, START_KEY) is not None
        or checked_out(primary, branch) is not None
    ):
        return [add]
    if origin_holds(primary, branch):
        return [f"{add} --take"]
    start = workspace.start_commit(primary, local, target_branch(primary, repo)[1])
    return [workspace.start_command(primary, branch, start), add]


def run_steps(commands: Sequence[str]) -> str:
    return ", then ".join(f"`{command}`" for command in commands)


def take_command(ws: layout.Workspace, repo: str, branch: str, based: bool = False) -> str:
    named = shlex.join(
        ["epc", "worktree", "add", branch, *(["--repo", repo] if len(ws.repos) > 1 else [])]
    )
    return f"{named}{' --base <branch>' if based else ''} --take"


def forward_of(ws: layout.Workspace, repo: str, branch: str) -> tuple[Path | None, str] | None:
    """(worktree holding repo's local branch or None, origin's ref) where origin's branch is ahead
    of the local one (behind_origin); None where it is not."""
    primary = layout.path(ws, repo)
    held = checked_out(primary, branch)
    held = Path(held) if held is not None else None
    remote = behind_origin(ws, repo, primary, branch, held)
    return (held, remote) if remote is not None else None


def task_plan(ws: layout.Workspace, repo: str, feature: str, task: str) -> Plan:
    primary = layout.path(ws, repo)
    branch = task_branch(feature, task)
    check_branch(branch, primary)
    target = layout.path(ws, repo, feature, task)
    if has_ref(primary, f"refs/heads/{branch}"):
        return existing(ws, repo, branch, target)
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(
            f"{repo} holds no branch {feature}; run `epc worktree add {feature} --repo {repo}`"
        )
    return Plan(repo, primary, target, branch, start=f"refs/heads/{feature}")


def relock(target: Path, reason: str) -> None:
    """Replaces git's lock on target in one step, where unlock and lock would leave a gap."""
    admin = layout.gitdir_of(target)
    assert admin is not None
    (admin / "locked.new").write_text(reason, encoding="utf-8")
    os.replace(admin / "locked.new", admin / "locked")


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
            f"{target} lacks files git has yet to write; once no git runs there, run "
            f"`git -C {shlex.quote(str(primary))} worktree remove -f -f {shlex.quote(str(target))}`, "
            "which deletes its files, then the command again"
        )
    return True


def create(plan: Plan) -> None:
    """Adds plan's worktree, or takes the peer or unfinished worktree at its target,
    locked as unfinished.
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
        raise Failure(uncommitted(target, "peer"))
    if git("rev-list", "-1", "HEAD", "--not", "--branches", "--remotes", cwd=target):
        raise Failure(
            f"the peer {target} holds commits no branch holds; run "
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
            raise Failure(
                f"{branch} of {repo} holds the peers {held or 'of the default, every repo'}; "
                f"a feature keeps its peers"
            )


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
            if found := workspace.match_shims(ws, [plan.repo]):
                raise Failure("; ".join(found))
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
            if plan.branch not in (None, task_branch(base or "", MERGE_TASK)):
                git("worktree", "unlock", str(plan.target), cwd=plan.primary)
    return failed


def add(
    branch: str,
    repos: Sequence[str] = (),
    base: str | None = None,
    peers: str | None = None,
    cwd: str | Path | None = None,
    take: bool = False,
) -> int:
    """branch may be an item, as provider.parse_name reads it:
    an open feature issue of the repo item_repo gives, its title naming the branch.
    A repo whose feature worktree is already on branch, with the base base names, takes no worktree;
    with take, or where the workspace owns the feature, it fast-forwards to origin's branch.
    peers: the --peers value, limiting the feature folder's peers.
    take: takes over a feature origin holds (feature_plan, forward_of);
    refuses one no chosen repo's origin holds, unless an orchestrator owns it.
    With the agents' app, the claim (tracking.Based.claim) is the last refusal:
    a plain add refuses a feature another orchestrator owns.
    Every refusal comes before any worktree is added.
    A claim whose worktree then fails stays, and the same command finishes the add.
    A failing setup keeps its worktree and exits 1."""
    cwd = Path(cwd or Path.cwd())
    ws = load(cwd)
    item, typed, found = item_of(branch), branch, None
    if item is not None:
        chosen = [item_repo(ws, branch, item, list(repos), cwd)]
    else:
        chosen = chosen_repos(ws, list(repos), cwd)
    rerun = tracking.add_command(ws, ",".join(chosen), typed, take, base, peers)
    if item is not None:
        session, issue, branch = tracking.feature_issue(
            ws, chosen[0], item[2], bare=item[1] is None and not repos, rerun=rerun
        )
        found = session, issue
    check_branch(branch, layout.path(ws, chosen[0]))
    check_folder(ws, branch)
    placed = [
        repo
        for repo in chosen
        if not unfinished(layout.path(ws, repo), layout.path(ws, repo, branch))
        and on_branch(ws, repo, branch)
        and (
            base is None
            or base_of(layout.path(ws, repo), repo, base)[0]
            == branch_config(layout.path(ws, repo), branch, BASE_KEY)
        )
    ]
    fresh = [repo for repo in chosen if repo not in placed]
    if peers is not None and fresh:
        peers = ",".join(peer_choice(ws, peers)) or NO_PEERS
        check_choice(ws, branch, [repo for repo in fresh if not on_branch(ws, repo, branch)], peers)
    if not take and not fresh and base is None and not agent.has_app(ws.root):
        for repo in placed:
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
        return 0
    for repo in chosen if take or agent.has_app(ws.root) else fresh:
        git("fetch", "-q", "--prune", "origin", cwd=layout.path(ws, repo))
    based = tracking.Based(ws, chosen, branch, rerun, take, found)
    check_owners(ws, chosen, branch, based, take)

    def claim() -> None:
        for repo in chosen:
            held = base_of(layout.path(ws, repo), repo, base)[0] if base is not None else None
            based.claim(repo, held)

    if not take and not fresh and not based.mine:
        for repo in placed:
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
        claim()
        return 0
    plans = [feature_plan(ws, repo, branch, base, based, take) for repo in fresh]
    forwards = [
        (repo, *found)
        for repo, found in (
            (repo, forward_of(ws, repo, branch) if take or repo in based.mine else None)
            for repo in chosen
        )
        if found
    ]
    choice = peers if peers is not None else held_config(ws, branch, PEERS_KEY)
    for plan in plans:
        if choice is not None:
            plan.config[PEERS_KEY] = choice
        if is_peer(plan.target):
            take_peer(plan)
    peer_plans = feature_peers(
        ws, branch, [repo for repo in peer_repos(ws, choice) if repo not in chosen]
    )
    check_places(ws, plans, peer_plans)
    claim()
    for repo, held, remote in forwards:
        move_to(layout.path(ws, repo), branch, held, remote)
    for repo in placed:
        if repo not in (found[0] for found in forwards):
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
    failed = workspace.match_shims(ws, [repo for repo, _, _ in forwards])
    failed += add_all(ws, plans + peer_plans)
    if failed:
        raise Failure("; ".join(failed))
    return 0


def check_owners(
    ws: layout.Workspace, chosen: list[str], branch: str, based: tracking.Based, take: bool
) -> None:
    """Refuses, without take, a feature whose issue's Owner line names another orchestrator
    (tracking.Based);
    with take, a branch no origin of chosen holds, unless an orchestrator owns it."""
    if not take:
        if based.others:
            repo, held = next(iter(based.others.items()))
            raise Failure(tracking.owned_elsewhere(held, branch, ws, repo))
        return
    if (
        any(has_ref(layout.path(ws, repo), f"refs/remotes/origin/{branch}") for repo in chosen)
        or based.others
        or based.mine
    ):
        return
    plain = tracking.add_command(ws, ",".join(chosen), branch)
    raise Failure(
        f"origin holds no {branch} in {', '.join(chosen)}; start it without --take: {plain}"
    )


def item_of(text: str) -> tuple[provider.GitHub | None, str | None, int] | None:
    """(host or None, owner/repo or None, number) of the item text names; None for a branch name."""
    try:
        return provider.parse_name(text)
    except ValueError:
        return None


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
        raise Failure(
            f"an issue or PR names one repo; pass one --repo: {','.join(given)} names {len(given)}"
        )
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
                f"the workspace holds no repo whose origin is {own}; it holds {listed}; run "
                "`epc repo add <url>`"
            )
        repo = held[0]
    else:
        repo = here or (given[0] if given else chosen_repos(ws, [], cwd)[0])
    if given and given[0] != repo:
        other = origins.get(given[0], (None, None))[1]
        fix = f", or `epc worktree add {other}#{number}`" if other else ""
        if own is not None:
            raise Failure(
                f"{text} names an issue of {repo}, whose origin is {own}, and --repo names {given[0]}; "
                f"run `epc worktree add {own}#{number}`{fix}"
            )
        raise Failure(
            f"{text} names {origins[repo][1] or repo}#{number} of this checkout's repo {repo}, and --repo "
            f"names {given[0]}; run `epc worktree add {number}`{fix}"
        )
    return chosen_repos(ws, [repo], cwd)[0]


def check_places(ws: layout.Workspace, plans: list[Plan], peer_plans: list[Plan]) -> None:
    taken = [
        str(plan.target)
        for plan in plans
        if not plan.held and not workspace.drop_folder(plan.target)
    ]
    if taken:
        raise Failure(f"{', '.join(taken)} exists")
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
        print(f"epc: {target} is on {task_branch(feature, task)} already")
    return add_all(ws, plans + peer_plans, feature)


def held_elsewhere(primary: Path, branch: str, at: Path) -> str | None:
    """The linked worktree, outside at, where git records branch; None where there is none."""
    held = checked_out(primary, branch)
    if held is None or os.path.realpath(held) in map(os.path.realpath, (primary, at)):
        return None
    return held


def switch_by_user(at: str | Path, branch: str) -> str:
    return f"the user runs `git -C {shlex.quote(str(at))} switch {shlex.quote(branch)}`"


def check_moved(ws: layout.Workspace, repo: str, feature: str) -> None:
    """Refuses a feature git records in a linked worktree outside its folder,
    naming the command for that worktree."""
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
    raise Failure(
        f"{feature} of {repo} has its worktree at {held}, not {at}; run `epc convert --worktrees`"
    )


def check_feature_folder(ws: layout.Workspace, repo: str, feature: str, fix: str) -> None:
    """Refuses a feature worktree that is missing, detached or on another branch.
    A feature in another linked worktree is refused as by check_moved;
    where no worktree has the feature checked out, the refusal names fix."""
    at = layout.path(ws, repo, feature)
    if not (at / ".git").exists():
        check_moved(ws, repo, feature)
    if not (at / ".git").exists() or is_peer(at):
        steps = add_steps(ws, repo, feature, fix)
        word = "" if steps == [fix] else "at the user's word "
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
            print(f"epc: kept {ws.root / folder} as it is: the repo holds no local branch {folder}")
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
Ending = tuple[list[tuple[Path, "str | None", list[Removal]]], dict[str, str]]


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
            f"the primary checkout {primary} of {repo} holds no branch, and {repo} no origin"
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
            raise Failure(f"{repo} holds no branch {feature}, the feature of task {task}")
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
    return refs, label if base == default else f"{label} and its base {base}"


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
        f"a submodule of {target} holds commits or a stash that no remote of it holds, in {found}; "
        f"push them, or the user drops them: run `{drop}`"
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
        raise Failure(
            f"{target} holds no .git, and git records a worktree there; move or delete it"
        )


def removal(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: str | None,
    listed: list[Listed],
    fetch: bool = True,
    remote_base: bool = False,
    squashed: Collection[str] = (),
    closed: bool = False,
) -> Removal | None:
    """None where the folder holds none and no task branch of it stands.
    listed: the Listed of each worktree of repo.
    fetch: fetch origin before a feature's test.
    remote_base: as for holding_refs.
    squashed: the commits whose changes are known to stand elsewhere (check_late);
    a task's HEAD or branch at one skips its test.
    closed: a feature whose PR closed unmerged goes with the commits that PR's head holds.
    Refuses a worktree holding another branch, uncommitted changes, a lock of the user's,
    commits only a submodule's repo in it holds, or an unfinished worktree whose run is alive.
    Refuses a peer holding commits no branch holds.
    Refuses a feature whose HEAD or branch holds commits outside origin's default branch
    and its base; with closed, those past its closed PR's head.
    Refuses a task whose HEAD sits outside its feature branch:
    a squash leaves its branch unmerged."""
    primary = layout.path(ws, repo)
    target = layout.path(ws, repo, feature, task)
    branch = feature if task is None else task_branch(feature, task)
    found = next((entry for entry in listed if entry.path == os.path.realpath(target)), None)
    if found is None:
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} is no worktree of {repo}; move or delete it")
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
    check_whole(target)
    present = target.is_dir()
    if present:
        unfinished(primary, target)
    if found.locked and not found.kit:
        raise Failure(f"git holds {target} locked; {unlock_step(primary, target)}")
    if present and uncommitted_lines(target):
        raise Failure(
            uncommitted(target, "peer" if found.peer else "feature" if task is None else "task")
        )
    if found.peer:
        if present:
            check_peer(target)
        check_submodules(ws, repo, target)
        return Removal(repo, primary, target, None, found.head, peer=True)
    if task is None and fetch and has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        except Failure as error:
            print(f"epc: {error}; the removal of {target} tests against the local refs")
    refs, holders = holding_refs(primary, repo, feature, task, remote_base)
    tip = tip_of(primary, branch)
    if task is not None:
        squashed = squashed or judged_heads(ws, repo, feature, task)
    heads = [found.head] if task is not None else [found.head, tip]
    revs = [rev for rev in heads if rev and rev not in squashed]
    if revs and git("rev-list", "--max-count=1", *revs, "--not", *refs, cwd=primary):
        if task is not None:
            raise Failure(
                f"task {task} of {repo} is unfinished: its HEAD sits outside {holders}; "
                f"{task_fixes(task, feature)}"
            )
        try:
            squashes = counted_squashes(ws, repo, *revs, *refs)
            why = finished(ws, repo, branch, revs[-1])
        except (provider.HostError, Failure) as error:
            # epc sync alone holds a base to origin's.
            rerun = "epc sync" if remote_base else f"epc worktree remove {shlex.quote(feature)}"
            raise Failure(
                f"{branch} of {repo} holds commits outside {holders}, the merged PRs unread: "
                f"{one_line(error)}; run `{rerun}` again"
            ) from None
        with replacing(primary, squashes) as env:
            unmerged = git("rev-list", "--max-count=1", *revs, "--not", *refs, cwd=primary, env=env)
        if unmerged:
            pull = closed_pull(ws, repo, branch) if closed else None
            if pull is None:
                raise Failure(
                    why or f"{branch} of {repo} holds commits outside {holders}; merge them first"
                )
            check_past(primary, target, branch, revs, pull)
            check_submodules(ws, repo, target)
            return Removal(repo, primary, target, branch, found.head, tip, closed=pull)
    if task is not None and tip and tip not in squashed:
        check_squashed(primary, repo, feature, task, branch, tip)
    check_submodules(ws, repo, target)
    return Removal(repo, primary, target, branch, found.head, tip)


def closed_pull(ws: layout.Workspace, repo: str, branch: str) -> provider.Details | None:
    """The PR by a core author that closed unmerged, where none is open.
    None for no such PR, a host failure or an origin without a provider."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return None
    try:
        return tracking.closed_pull(provider.session_of(host, ws.root), own, branch)
    except provider.HostError:
        return None


def check_past(
    primary: Path, target: Path, branch: str, revs: list[str], pull: provider.Details
) -> None:
    """Refuses revs holding commits past the head of pull, or where primary lacks that head."""
    if not has_commit(primary, pull.sha):
        raise Failure(
            f"{pull.reference}, the PR of {branch} closed unmerged, has its head {pull.sha[:12]} outside "
            f"{primary}; run `git -C {shlex.quote(str(primary))} fetch origin pull/{pull.number}/head`"
        )
    past = git("rev-list", *revs, "--not", pull.sha, cwd=primary).split()
    if past:
        named = shlex.quote(branch)
        raise Failure(
            f"{branch} holds the commits {', '.join(commit[:12] for commit in past)} past the head "
            f"{pull.sha[:12]} of {pull.reference}, closed unmerged; open a PR for the commits, or run "
            f"`git -C {shlex.quote(str(primary))} worktree remove {shlex.quote(str(target))}`, then "
            f"`git -C {shlex.quote(str(primary))} branch -D {named}`"
        )


def check_squashed(
    primary: Path, repo: str, feature: str, task: str, branch: str, tip: str
) -> None:
    """Refuses a task branch, at tip, whose changes its feature branch lacks:
    merging the branch into the feature yields a tree other than the feature's.
    A git merge-tree that fails to run refuses too, leaving the branch's deletion to the user.
    git 2.39, the kit's floor, runs it."""
    run = subprocess.run(
        ["git", "merge-tree", "--write-tree", f"refs/heads/{feature}", tip],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    if run.returncode == 1:
        raise Failure(
            f"the changes of task {task} conflict with {feature}; once {feature} holds the changes, run "
            f"`git -C {shlex.quote(str(primary))} branch -D {branch}`"
        )
    if run.returncode != 0:
        raise Failure(
            f"git merge-tree --write-tree {feature} {branch} exited {run.returncode} in {primary}; once "
            f"{feature} holds the changes of task {task}, run "
            f"`git -C {shlex.quote(str(primary))} branch -D {branch}`"
        )
    if run.stdout.split("\n", 1)[0].strip() != git(
        "rev-parse", f"refs/heads/{feature}^{{tree}}", cwd=primary
    ):
        raise Failure(
            f"task {task} of {repo} is unfinished: {branch} holds changes outside {feature}; "
            f"{task_fixes(task, feature)}"
        )


def abort_fix(feature: str) -> str:
    return f"epc worktree merge --abort {shlex.quote(feature)}"


def task_fixes(task: str, feature: str) -> str:
    if task == MERGE_TASK:
        return (
            f"run `epc worktree merge --continue {shlex.quote(feature)}`, or `{abort_fix(feature)}`"
        )
    found = layout.task(task)
    patch = found is not None and found.patch
    named = f"{task} {shlex.quote(feature)}" if patch else task
    return (
        f"run `{tracking.finish_command(task, feature if patch else None, tracking.MESSAGE)}`, or "
        f"`epc task cancel {named} --reason <text>`"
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
        raise Failure(f"{command}: {run.stderr.strip() or run.stdout.strip()}")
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
    primaries = {
        name: layout.path(ws, name)
        for name in ws.repos
        if (layout.path(ws, name) / ".git").is_dir()
    }
    listed = {name: worktrees(primary) for name, primary in primaries.items()}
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
            switch = f"`git -C {shlex.quote(str(target))} switch {branch}`"
            who = f"run {switch}, then" if task is not None else f"the user runs {switch}; then run"
            refusals.append(
                f"{target} has {found.branch} checked out in place of {branch}; {who} `{rerun}`"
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
        uncommitted(found.target, "peer" if found.peer else "feature")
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
    patch = task is not None and task.patch
    if (
        any(removes_task(ws, name) for name in names[1:])
        or task is not None
        and len(names) > (2 if patch else 1)
    ):
        raise Failure(
            "a call names feature branches or one task: run `epc worktree remove <branch>...`, or "
            "`epc worktree remove <task>`, a patch's <repo>#0.1 followed by its branch"
        )
    if task is None:
        for name in names:
            if layout.TYPED_TASK.fullmatch(name) and not branch_held(ws, name):
                raise Failure(
                    f"{name} names no branch; to remove the task's folder, run "
                    f"`epc worktree remove {task_named(ws, name, cwd)}`"
                )
        return remove_folders(ws, names, closed=True)
    repo = task.repo
    rerun = shlex.join(["epc", "worktree", "remove", *names])
    if len(names) > 1:
        return remove_folders(ws, names[1:], rerun, task)
    if patch:
        return remove_folders(
            ws,
            [
                task_feature(
                    ws, repo, task, f"epc worktree remove {task} <branch>", "nothing to remove"
                )
            ],
            rerun,
            task,
        )
    found = task_features(ws, repo, task)
    if not found:
        raise Failure(f"no task folder holds {task}; nothing to remove")
    if len(found) > 1:
        raise Failure(
            f"task folders of {task} sit on the branches {', '.join(found)}; run "
            f"`git -C {shlex.quote(str(layout.path(ws, repo)))} worktree remove <folder>` on each stale one"
        )
    commit = task_commit(ws, repo, found[0], task, rerun)
    judged = check_late(ws, repo, found[0], task, commit) if commit is not None else ()
    remove_folders(ws, found, rerun, task, squashed=judged)
    if commit is None:
        replan(ws, repo, found[0], task)
    return 0


def replan(ws: layout.Workspace, repo: str, feature: str, task: layout.Task) -> None:
    """A Blocked line stays, and so does the line of a feature another orchestrator owns.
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
            f"epc: {reference}: task {task}'s line went unwritten: {reason}; its line stays as it is, so run "
            f"`epc task start {task} --take` again",
            flush=True,
        )


def task_features(ws: layout.Workspace, repo: str, task: str) -> list[str]:
    """The features whose folders hold task, one deleted by hand or its branch gone included,
    or where there are none, those whose branch of task alone a killed removal left."""
    primary, root = layout.path(ws, repo), ws.root.resolve()
    out = []
    for listed in worktrees(primary):
        place = Path(listed.path)
        if listed.peer or root / layout.TASKS not in place.parents:
            continue
        laid, feature, held = layout.laid_out(ws, place.relative_to(root).parts)
        if laid == repo and held == task_folder(task) and feature not in out:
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
        raise Failure(f"no task folder holds {task}; " + (missing or f"run `{usage}`"))
    if len(found) > 1:
        raise Failure(
            f"task folders of {task} sit on the branches {', '.join(found)}; run `{usage}`"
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
    closed: bool = False,
) -> tuple[Path, list[Removal]]:
    """(folder, the Removal of each worktree in it).
    Refuses with every reason a worktree stays.
    listed: repo -> the Listed of each worktree of the repo.
    squashed and closed: as for removal."""
    name = branch if task is None else task_branch(branch, task)
    folder = layout.path(ws, next(iter(ws.repos)), branch, task).parent if ws.repos else ws.root
    refusals, removals = [], []
    if task is None:
        tasks = open_tasks(ws, branch, listed)
        merging = [path for path in tasks if path.parent.name == MERGE_TASK]
        tasks = [path for path in tasks if path.parent.name != MERGE_TASK]
        if merging:
            refusals.append(
                f"{branch} holds a merge under way at {', '.join(map(str, merging))}; "
                f"{task_fixes(MERGE_TASK, branch)}"
            )
        if tasks:
            refusals.append(
                f"{branch} holds the task worktrees {', '.join(map(str, tasks))}; run "
                "`epc worktree remove <task>` on each first"
            )
    for repo in listed:
        try:
            found = removal(ws, repo, branch, task, listed[repo], squashed=squashed, closed=closed)
            if found is None and task is None:
                check_moved(ws, repo, branch)
        except Failure as error:
            refusals.append(str(error))
            continue
        if found:
            removals.append(found)
    if refusals:
        raise Failure("; ".join(refusals))
    if not removals:
        raise Failure(f"{folder} holds no worktree of {name}")
    return folder, removals


def remove_folders(
    ws: layout.Workspace,
    branches: Iterable[str],
    rerun: str | None = None,
    task: str | None = None,
    echo: bool = False,
    squashed: Collection[str] = (),
    closed: bool = False,
) -> int:
    """rerun: the command to run again after a failure; by default the one removing that branch.
    echo prints each git command.
    squashed and closed: as for removal."""
    listed = {
        repo: worktrees(layout.path(ws, repo))
        for repo in ws.repos
        if (layout.path(ws, repo) / ".git").is_dir()
    }
    refusals, folders = [], []
    for branch in dict.fromkeys(branches):
        try:
            found = folder_removals(ws, branch, task, listed, squashed, closed)
            folders.append((branch, *found))
        except Failure as error:
            refusals.append(str(error))
    if refusals:
        raise Failure("; ".join(refusals))
    failed = []
    for branch, folder, removals in folders:
        again = rerun or f"epc worktree remove {shlex.quote(branch)}"
        failed += remove_all(ws, removals, again, echo)
        remove_empty(folder, ws.root)
    if failed:
        raise Failure("; ".join(failed))
    return 0


# A task named by an owner/repo that is no repo's origin, and the fix.
NO_ORIGIN = "the workspace holds no repo whose origin is {own}"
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
        raise Failure(f"{text} names no task; write {TASK_FORM}")
    own, repo, digits = match["own"], match["repo"], match["digits"]
    if own is not None:
        repo = origin_repo(ws, own)
        if repo is None:
            raise Failure(f"{NO_ORIGIN.format(own=own)}; {ADD_REPO}")
    elif repo is None:
        repo = current_repo(ws, cwd or Path.cwd())
        if repo is None:
            raise Failure(
                f"{text} names no repo, and the current directory is in none; write <repo>#{digits}, "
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
            raise Failure(
                f"{layout.path(ws, repo, feature, task).parent} holds no task worktree of {repo}"
            )
        return repo
    found = [
        repo
        for repo in ws.repos
        if (layout.path(ws, repo, feature, task) / ".git").exists()
        and not is_peer(layout.path(ws, repo, feature, task))
    ]
    if len(found) != 1:
        raise Failure(
            f"{layout.path(ws, next(iter(ws.repos)), feature, task).parent} holds no task worktree"
            if not found
            else f"the task folder of {task} holds several task worktrees: {', '.join(found)}"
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
        raise Failure(f"git {' '.join(args)}: {run.stderr.decode(errors='replace').strip()}")
    return run.stdout


def patch_id(cwd: str | Path, diff: bytes) -> bytes:
    """Empty for an empty diff."""
    run = subprocess.run(
        ["git", "patch-id", "--stable"],
        cwd=cwd,
        input=diff,
        capture_output=True,
        env=config.project_env(),
    )
    return run.stdout.split(b" ", 1)[0]


def in_progress(checkout: str | Path, name: str) -> bool:
    return Path(
        git("rev-parse", "--path-format=absolute", "--git-path", name, cwd=checkout)
    ).exists()


def past_commits(
    primary: Path, checkout: Path, feature: str, branch: str, *known: str
) -> list[str]:
    """The commits HEAD of checkout holds past branch, feature, here and on origin, and known,
    oldest first."""
    refs = [f"refs/heads/{branch}", f"refs/heads/{feature}", f"refs/remotes/origin/{feature}"]
    held = [ref for ref in refs if has_ref(primary, ref)]
    return git("rev-list", "--reverse", "HEAD", "--not", *held, *known, cwd=checkout).split()


def check_held(primary: Path, checkout: Path, feature: str, branch: str) -> None:
    """Refuses a task worktree whose HEAD holds commits (past_commits), naming the commands
    that bring them to branch.
    One that makes the task's own change is no work of someone's:
    a finish that stopped leaves its commit there."""
    past = past_commits(primary, checkout, feature, branch)
    own = next((commit for commit in past if is_own(checkout, feature, branch, commit)), None)
    past = [commit for commit in past if commit != own]
    if past:
        named = " ".join(commit[:12] for commit in past)
        raise Failure(
            f"{checkout} holds commits outside {branch}; {bring(checkout, branch, named)}"
        )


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


def check_late(
    ws: layout.Workspace, repo: str, feature: str, task: layout.Task, commit: str
) -> list[str]:
    """Returns the heads of the branch and worktree of task, on feature as commit,
    for the removal to drop: each is the one commit was built from, or another branch contains it,
    or feature holds its change since then.
    Refuses any other head, naming how a new task takes it in,
    and a feature that lacks commit, which origin's holds."""
    primary, checkout = layout.path(ws, repo), layout.path(ws, repo, feature, task)
    branch, kept = task_branch(feature, task), f"refs/heads/{feature}"
    finish = tracking.finish_command(task, feature, sections=None)
    if not is_ancestor(primary, commit, kept):
        raise Failure(
            f"{feature} lacks {commit[:12]}, the commit of {task} on origin; run `{finish}`"
        )
    tip = tip_of(primary, branch)
    heads = [tip] if tip else []
    present = live_record(checkout) is not None
    if present:
        heads.append(git("rev-parse", "HEAD", cwd=checkout))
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
        base = plain_commit(primary, f"{start}^{{tree}}")
        ours, theirs = (plain_commit(primary, f"{rev}^{{tree}}", base) for rev in (kept, head))
        tree, conflicts = merge_tree(primary, ours, theirs)
        return not conflicts and tree == git("rev-parse", f"{kept}^{{tree}}", cwd=primary)

    late = [head for head in dict.fromkeys(heads) if not stands(head)]
    if not late:
        return heads
    named = shlex.quote(feature)
    if task.patch:
        new = (
            f"`epc worktree add <branch> --repo {repo} --base {named}`, "
            f"then `epc task start {task} <branch>`"
        )
    else:
        host, own = tracking.served(ws, repo)
        add = f"`epc task add {own}#{task.number} --title <title>`, then " if host else ""
        new = f"{add}`epc task start {repo}#{task.number}.<k> {named}`"
    merges = ", then ".join(f"`git merge {head[:12]}`" for head in late)
    starts = [(start, head) for head in late if (start := since(head))]
    shows = ", ".join(f"`git diff {start[:12]} {head[:12]}`" for start, head in starts)
    raise Failure(
        f"{task} is on {feature} as {commit[:12]}, and {checkout if present else branch} holds later "
        f"work; for a new task, run {new}; in its worktree "
        + (f"see the later work with {shows}, then " if shows else "")
        + f"run {merges}, and make again by hand what the merge leaves out; then run `{finish}`"
    )


def judged_heads(ws: layout.Workspace, repo: str, feature: str, task: str) -> Collection[str]:
    """check_late's heads of a task that is on feature; none for an unfinished one."""
    commit = landed(ws, repo, feature, task)
    return check_late(ws, repo, feature, layout.Task(task), commit) if commit else ()


def bring(checkout: Path, branch: str, commits: str) -> str:
    git_in = f"git -C {shlex.quote(str(checkout))}"
    return f"run `{git_in} switch --no-overwrite-ignore {shlex.quote(branch)}`, then `{git_in} cherry-pick {commits}`"


def put_back(primary: Path, checkout: Path, feature: str, branch: str, commit: str) -> str:
    """Switches the task worktree a finish detached back to branch.
    HEAD moves first to commit, the last the finish made, whose files the index holds:
    what someone changed or committed meanwhile then stands uncommitted,
    and git refuses a switch that would overwrite it.
    A worktree on a branch stays as it is.
    Returns what changed meanwhile, and the fix of a refused switch, for the finish's failure;
    empty for neither."""
    if not is_detached(checkout):
        return ""
    paths, theirs, refusal = [], [], None
    try:
        head = git("rev-parse", "HEAD", cwd=checkout)
        theirs = past_commits(primary, checkout, feature, branch, commit)
        if head != commit:
            shown("update-ref", "--no-deref", "HEAD", commit, head, cwd=checkout, echo=True)
        paths = uncommitted_paths(checkout)
        shown(*SWITCH, branch, cwd=checkout, echo=True)
    except Failure as error:
        refusal = one_line(error)
    said = []
    if paths or theirs:
        among = f", from the commit {', '.join(c[:12] for c in theirs)} too" if theirs else ""
        said.append(
            f"{checkout} holds uncommitted what changed meanwhile: {some(paths) or 'no file'}{among}"
        )
    # A failing post-checkout hook fails a switch git made.
    if refusal is not None and is_detached(checkout):
        said.append(
            f"{refusal}; {checkout} stays off {branch}: commit or move the changes there, then "
            + bring(checkout, branch, "<commit>")
        )
    return "; ".join(said)


def take_back(primary: Path, checkout: Path, feature: str, branch: str, rerun: str) -> None:
    """Puts a task worktree that a killed finish left off branch back on it.
    A finish killed in its check left the task's change staged on the feature's head."""
    if not is_detached(checkout):
        if git("branch", "--show-current", cwd=checkout) != branch:
            shown(*SWITCH, branch, cwd=checkout, echo=True)
        return
    head = git("rev-parse", "HEAD", cwd=checkout)
    _, _, tree, conflicts = merged_task(checkout, feature, branch, head)
    own = not conflicts and git("write-tree", cwd=checkout) == tree
    built = plain_commit(checkout, tree, head) if own else head
    left = put_back(primary, checkout, feature, branch, built)
    if left:
        raise Failure(f"{left}; then run `{rerun}` again")


class StepsEnded(Failure):
    """The process of a command's steps ended without reporting an error."""


class Report:
    """What the steps of a command reached, which their caller reads once they end.
    path: the file that carries the values out of a process of their own; None for none."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.values: dict[str, Any] = {}

    def note(self, **values: object) -> None:
        self.values.update(values)
        if self.path is not None:
            part = self.path.with_suffix(".part")
            part.write_text(json.dumps(self.values), encoding="utf-8")
            os.replace(part, self.path)

    def read(self, path: Path) -> None:
        if path.exists():
            self.values = json.loads(path.read_text(encoding="utf-8"))


def run_held(
    command: str | None,
    ws: layout.Workspace,
    checkout: Path,
    report: Report,
    steps: Callable[..., Value],
    **args: object,
) -> Value:
    """steps(ws, report, **args), run in a process of its own in checkout, its value returned;
    args and the value pass as JSON.
    Where command, the checkout's check, is named,
    epc lock starts the process, so that one check turn spans the steps.
    A refusal by the lock raises TurnRefused;
    a process that ends without reporting an error, StepsEnded."""
    assert isinstance(steps, FunctionType)
    with tempfile.TemporaryDirectory(prefix="epicycle-steps.") as folder:
        path = Path(folder) / "report.json"
        payload = json.dumps(
            {"cwd": os.getcwd(), "report": str(path), "steps": steps.__name__, "args": args}
        )
        lib = str(Path(__file__).resolve().parent.parent)
        env = environment.copy(without=config.HOOK_GIT_VARIABLES)
        turn = command is not None
        try:
            status, line, seen = run_passing([*HELD_ARGV, lib, payload], checkout, env, turn)
        finally:
            report.read(path)
    if turn and status == lock.REFUSED:
        raise refused("the check turn", line, seen)
    if "error" in report.values:
        raise Failure(report.values["error"])
    if status != 0:
        raise StepsEnded(f"the process of its steps ended with exit status {status}")
    return report.values["value"]


def await_children(signum: int, frame: FrameType | None) -> None:
    """Exits once no child of this process runs:
    a child's processes then stay in the tree that MAP ends."""
    with contextlib.suppress(ChildProcessError):
        while True:
            os.wait()
    with contextlib.suppress(RuntimeError):
        sys.stdout.flush()
    os._exit(128 + signum)


def held_main(payload: str) -> int:
    """Runs the steps that payload names, writing their Report."""
    for signum in ENDING:
        if signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, await_children)
    data = json.loads(payload)
    # A directory that went during the wait stays unentered: the steps refuse ahead of a use of cwd.
    with contextlib.suppress(FileNotFoundError):
        os.chdir(data["cwd"])
    report = Report(Path(data["report"]))
    every = (finish_steps, merge_base_steps, continue_steps, check_steps)
    steps = {found.__name__: found for found in every}
    try:
        report.note(value=steps[data["steps"]](load(data["cwd"]), report, **data["args"]))
    except (Failure, launcher.Failure, layout.LayoutError, config.ConfigError) as error:
        report.note(error=str(error))
        return 1
    return 0


class Disturbed(Failure):
    """Files of a worktree that changed beside the command using them.
    The message holds the paths and the fix."""


class Standing(NamedTuple):
    """The files of a checkout, as git reads them.
    tree: the index's.
    loose: the paths whose files the index lacks or holds with other content,
    a submodule's own files aside."""

    head: str
    tree: str
    loose: list[str]


def standing(checkout: Path) -> Standing:
    options = ("--porcelain", "-z", "--no-renames", "--untracked-files=normal")
    status = raw("status", *options, "--ignore-submodules=all", cwd=checkout)
    return Standing(
        git("rev-parse", "HEAD", cwd=checkout),
        git("write-tree", cwd=checkout),
        [entry[3:].decode(errors="replace") for entry in status.split(b"\0") if entry[1:2].strip()],
    )


def changed_paths(checkout: Path, old: str, new: str) -> list[str]:
    options = ("-r", "--name-only", "--no-renames", "--ignore-submodules=none", "-z")
    listed = raw("diff-tree", *options, old, new, cwd=checkout)
    return [path.decode(errors="replace") for path in listed.split(b"\0") if path]


def uncommitted_paths(checkout: Path) -> list[str]:
    held = standing(checkout)
    return list(dict.fromkeys([*held.loose, *changed_paths(checkout, held.head, held.tree)]))


def check_standing(ws: layout.Workspace, repo: str, checkout: Path, kind: str = "feature") -> str:
    """run_check for the files checkout holds; returns their HEAD.
    A pass counts for files that stood still: raises Disturbed where HEAD or the index
    changed meanwhile, or where a file differs from the index."""
    before = standing(checkout)
    run_check(ws, repo, checkout, kind)
    after = standing(checkout)
    if after == before and not after.loose:
        return before.head
    paths = [*after.loose, *changed_paths(checkout, before.tree, after.tree)]
    if after.head != before.head:
        paths.insert(0, f"HEAD, now {after.head[:12]}")
    raise Disturbed(
        f"{some(dict.fromkeys(paths))} changed during the check; "
        "have git ignore, or commit, what the check wrote; commit in the task what someone changed"
    )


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
    # One parent holding the task's start serves a feature rewritten under the task too.
    base = plain_commit(checkout, f"{start}^{{tree}}")
    ours, theirs = (plain_commit(checkout, f"{side}^{{tree}}", base) for side in (head, tip))
    tree, conflicts = merge_tree(checkout, ours, theirs)
    return start, tip, tree, conflicts


def build(
    ws: layout.Workspace,
    report: Report,
    repo: str,
    primary: Path,
    checkout: Path,
    feature: str,
    head: str,
    branch: str,
    paragraphs: list[str],
    writer: Writer,
) -> tuple[str, str]:
    """Commits the net change of branch onto head, the feature's, in the task worktree at checkout.
    The merged files become a commit before the worktree changes, noted in report as built,
    with the tip of branch it holds: git then refuses a switch to it that would overwrite a file.
    The check sees the change staged on head.
    Refuses a conflict, a result whose change differs from the task's, and a failing check;
    raises Disturbed for files that changed meanwhile or that block the switch.
    paragraphs: the commit message's paragraphs.
    writer: the Writer that names the author.
    Returns the commit and the tree its check ran on."""
    start, tip, tree, conflicts = merged_task(checkout, feature, branch, head)
    if conflicts:
        raise Failure(f"{branch} conflicts with {feature} in {some(conflicts)}")
    wanted, made = (
        patch_id(primary, raw("diff-tree", "-p", "-U0", "--binary", old, new, cwd=primary))
        for old, new in ((start, tip), (head, tree))
    )
    if made != wanted:
        raise Failure(
            f"the change {branch} makes on {feature} differs from the task's own, "
            f"{start[:12]}..{branch}"
        )
    built = plain_commit(checkout, tree, head)
    report.note(built=built, tip=tip)
    try:
        shown(*SWITCH, "--detach", built, cwd=checkout, echo=True)
    except Failure as error:
        # git lists files on lines of their own; a merge under way it names with its fix.
        fix = f"; commit or move those files in {checkout}" if "\n\t" in str(error) else ""
        raise Disturbed(f"{one_line(error)}{fix}") from None
    held = uncommitted_paths(checkout)
    if held:
        raise Disturbed(
            f"{checkout} holds uncommitted {some(held)}; commit or move them, "
            f"or merge {feature} into {branch} there"
        )
    shown("reset", "-q", "--soft", head, cwd=checkout, echo=True)
    check_standing(ws, repo, checkout)
    shown(
        "commit",
        "-q",
        *(arg for text in paragraphs for arg in ("-m", text)),
        cwd=checkout,
        echo=True,
        env=writer.author_env(),
    )
    commit, *parents = git("rev-list", "--parents", "-n", "1", "HEAD", cwd=checkout).split()
    if parents != [head]:
        raise Disturbed(f"HEAD of {checkout} moved, now {commit[:12]}")
    return commit, tree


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


def check_stayed(primary: Path, checkout: Path, branch: str, refusal: str) -> None:
    """Refuses a task whose branch or worktree went while its command waited."""
    if not has_ref(primary, f"refs/heads/{branch}") or not (checkout / ".git").exists():
        raise Failure(refusal)


def went(checkout: Path, rerun: str) -> str:
    return f"the task of {checkout} finished or was removed during the wait; run `{rerun}` again"


def check_worktrees(ws: layout.Workspace, repo: str, feature: str, checkout: Path) -> None:
    check_feature_worktree(ws, repo, feature)
    if uncommitted_lines(checkout):
        raise Failure(uncommitted(checkout, "task"))


def check_feature_worktree(ws: layout.Workspace, repo: str, feature: str) -> None:
    check_feature_folder(
        ws, repo, feature, shlex.join(["epc", "worktree", "add", feature, "--repo", repo])
    )
    feature_at = layout.path(ws, repo, feature)
    if uncommitted_lines(feature_at):
        raise Failure(uncommitted(feature_at, "feature"))


def some(names: Collection[str]) -> str:
    first, more = list(names)[:8], len(names) - 8
    return ", ".join(first) + (f" and {more} more" if more > 0 else "")


def uncommitted(checkout: Path, kind: str) -> str:
    """kind: peer, feature or task."""
    fix = {
        "peer": "the user discards",
        "feature": "the user moves or discards",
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
        moved = f"run `{add}` and commit where the task moved them, else " if kind == "task" else ""
        said.append(
            f"for the submodules at another commit than its files name, {moved}run `{update}`"
        )
    named = f"the peer {checkout}" if kind == "peer" else checkout
    return f"{named} holds uncommitted changes; {'; '.join(said)}"


def is_behind(checkout: Path, path: str) -> bool:
    """Whether path is a submodule that git submodule update brings to its pin, losing nothing."""
    gitdir = layout.gitdir_of(checkout / path)
    if gitdir is None or gitdir == checkout / path / ".git":
        return False
    return not uncommitted_lines(checkout / path) and not holds_alone(gitdir, "HEAD")


class Writer:
    """How a task commit is written and pushed.
    All None: the user authors the commits and the push goes to origin as configured.

    author   [name, email] of the agents' bot, the commits' author; the name is the bot's login
    url      the HTTPS URL on GitHub the push goes to with token; None for none
    token    function that reads the app's installation token of the repo, called at each push
    waiting  why the push and host steps wait: no app, or no token for the account,
             in an agent session
    outside  whether only a run outside the agent's session ends the wait
    at_work  the check of the feature's PRs (check_at_work), called directly ahead of the push;
             set by the steps that push
    """

    def __init__(
        self,
        author: list[str] | None = None,
        url: str | None = None,
        token: Callable[[], str] | None = None,
        waiting: str | None = None,
        outside: bool = False,
    ) -> None:
        self.author, self.url, self.token, self.waiting = author, url, token, waiting
        self.outside = outside
        self.at_work: Callable[[], object] | None = None

    def waits(self, held: str, rerun: str, again: str = "") -> str:
        """The line that held waits, with the run of rerun that ends the wait."""
        if self.outside:
            step = f"the user runs `{rerun}` in a terminal outside the agent's session"
        else:
            step = f"then run `{rerun}`{again}"
        return f"{held}: {self.waiting}; {step}"

    def author_env(self) -> dict[str, str]:
        return (
            {"GIT_AUTHOR_NAME": self.author[0], "GIT_AUTHOR_EMAIL": self.author[1]}
            if self.author
            else {}
        )

    def push_env(self, cwd: str | Path) -> dict[str, str]:
        """Adds, through GIT_CONFIG_COUNT past the entries the project environment holds:
        the URL mapped to itself, whose full length beats a user's rule rewriting a prefix of it;
        the token, through the only credential helper left for the URL's host;
        the URL's extra headers, emptied.
        Refuses a push a user's rule still rewrites: one naming the full URL, which git ranks first,
        then one whose token goes unread."""
        assert self.url is not None and self.token is not None
        held = config.project_env().get("GIT_CONFIG_COUNT", "")
        count = int(held) if held.isdigit() else 0
        entries = [
            (f"url.{self.url}.insteadOf", self.url),
            (f"url.{self.url}.pushInsteadOf", self.url),
        ]
        rule = pushed_to(cwd, self.url, config_env(entries, count))[1]
        if rule:
            raise Unpushed(
                f"git's {rule} rewrites epc's push to {self.url}; remove that rule or narrow it off that URL"
            )
        url = urllib.parse.urlsplit(self.url)
        host = f"{url.scheme}://{url.netloc.rpartition('@')[2]}"
        entries += [
            (f"credential.{host}.helper", ""),
            (f"credential.{host}.helper", HELPER),
            (f"http.{self.url}.extraHeader", ""),
        ]
        try:
            token = self.token()
        except (config.ConfigError, layout.LayoutError) as error:
            raise Unpushed(f"the app's token for the push went unread: {error}") from None
        return dict(config_env(entries, count), GIT_TERMINAL_PROMPT="0", **{PUSH_TOKEN: token})


class Unpushed(Failure):
    """A push stopped before origin saw it."""


def config_env(entries: list[tuple[str, str]], count: int) -> dict[str, str]:
    env = {"GIT_CONFIG_COUNT": str(count + len(entries))}
    for index, (key, value) in enumerate(entries, count):
        env.update({f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value})
    return env


def pushed_to(cwd: str | Path, url: str, env: dict[str, str]) -> tuple[str, str | None]:
    """(pushed URL, rule).
    pushed URL: where git pushes url to from cwd, env's variables added.
    rule: the rewriting url.<base>.pushInsteadOf or url.<base>.insteadOf, an HTTP(S) base's
    credentials hidden; None where url stays.
    git ranks the rules: the longest pushInsteadOf prefix matching url,
    else the longest insteadOf one.
    Of equal lengths, the base the config names first wins, then its first prefix listed."""
    run = subprocess.run(
        ["git", "config", "-z", "--get-regexp", r"^url\..*\.(push)?insteadof$"],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=dict(config.project_env(), **env),
    )
    rules = {"pushInsteadOf": {}, "insteadOf": {}}
    for key, _, prefix in (entry.partition("\n") for entry in run.stdout.split("\0") if entry):
        kind = "pushInsteadOf" if key.endswith(".pushinsteadof") else "insteadOf"
        rules[kind].setdefault(key[len("url.") : -len(kind) - 1], []).append(prefix)
    for kind, bases in rules.items():
        found = [
            (len(prefix), -order, -place, base, prefix)
            for order, (base, prefixes) in enumerate(bases.items())
            for place, prefix in enumerate(prefixes)
            if url.startswith(prefix)
        ]
        if found:
            *_, base, prefix = max(found)
            target = base + url[len(prefix) :]
            hidden = re.sub(r"^(https?://)[^/@]*@", r"\1<credentials>@", base)
            return target, None if target == url else f"url.{hidden}.{kind}"
    return url, None


def writer_of(ws: layout.Workspace, repo: str, rerun: str) -> Writer:
    """The Writer of a task commit in ws's repo.
    With the agents' app: its bot, pushing to the entry's HTTPS URL whatever form origin takes.
    Without the app: the user, waiting in an agent session.
    Off GitHub: the user, pushing as configured.
    Refuses where the host lacks the app, its bot goes unread or the app gives no token;
    rerun names the command to run again."""
    host, served = tracking.served(ws, repo)
    if host is not provider.PROVIDERS[0]:
        return Writer()
    try:
        token = agent.token(served, ws.root)
    except agent.NamesAccount as error:
        if environment.agent_session():
            return Writer(waiting=error.reason, outside=True)
        return Writer()
    except agent.NoApp as error:
        return Writer(waiting=str(error)) if environment.agent_session() else Writer()
    except agent.Missing as error:
        raise Failure(str(error)) from None
    except agent.Failure as error:
        raise Failure(f"{error}; then run `{rerun}` again") from None
    try:
        author = agent.author(ws.root, token)
    except agent.Missing as error:
        raise Failure(str(error)) from None
    except agent.Failure as error:
        raise Failure(
            f"the agents' bot, the commit's author, went unread: {error}; run `{rerun}` again once it reads"
        ) from None
    return Writer(author, host.git_url(served), functools.partial(agent.token, served, ws.root))


def unlock_step(primary: str | Path, target: str | Path) -> str:
    """What clears the lock git holds on the worktree at target."""
    return (
        "wait until its holder ends, or the user unlocks it with "
        f"`git -C {shlex.quote(str(primary))} worktree unlock {shlex.quote(str(target))}`"
    )


def one_line(text: object) -> str:
    return "; ".join(line.strip() for line in str(text).splitlines() if line.strip())


# The fix for a private term in a commit made before the step that refuses it.
HELD_FIX = "ask the user to rewrite that commit without the term"


class Moved(Failure):
    """A feature branch that moved during a task commit's build, locally or on origin.
    ref: the branch as named; detail: git's refusal or None."""

    def __init__(self, ref: str, detail: str | None = None) -> None:
        super().__init__(f"{ref} moved" + (f": {detail}" if detail else ""))
        self.ref, self.detail = ref, detail


def push_commit(
    ws: layout.Workspace, repo: str, feature: str, commit: str, writer: Writer
) -> Failure | None:
    """Pushes as writer does: to writer's URL with its token, else to origin.
    Origin's tracking ref and feature's upstream follow.
    Refuses, as Unpushed, where a commit the push would send holds a private term.
    With the agents' app, raises for a feature another orchestrator owns (check_owner).
    Returns the push's Failure, origin fetched; None where origin holds commit."""
    primary, cwd = layout.path(ws, repo), layout.path(ws, repo, feature)
    cwd = cwd if cwd.is_dir() else primary
    found = privacy.refusals(primary, [commit], HELD_FIX, workspace=ws.root)
    if found:
        return Unpushed("\n".join(found))
    try:
        env = writer.push_env(cwd) if writer.url is not None else None
    except Failure as error:
        return error
    assert writer.at_work is not None
    check_owner(ws, repo, feature, writer)
    writer.at_work()
    try:
        ref = f"{commit}:refs/heads/{feature}"
        shown("push", "-q", writer.url or "origin", ref, cwd=cwd, echo=True, env=env)
        if writer.url is not None:
            shown("update-ref", f"refs/remotes/origin/{feature}", commit, cwd=cwd, echo=True)
    except Failure as error:
        # The push may have passed and its answer not come.
        with contextlib.suppress(Failure):
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        if not pushed(primary, feature, commit):
            return error
    git("config", f"branch.{feature}.remote", "origin", cwd=primary)
    git("config", f"branch.{feature}.merge", f"refs/heads/{feature}", cwd=primary)
    return None


def push(ws: layout.Workspace, repo: str, feature: str, fix: str, writer: Writer) -> list[str]:
    """Returns the failures, each ending in fix."""
    primary = layout.path(ws, repo)
    if not has_origin(primary):
        return []
    head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    error = push_commit(ws, repo, feature, head, writer)
    return [f"{one_line(error)}; {fix}"] if error else []


def diverged(primary: Path, feature: str, at: Path | None) -> str:
    """The refusal for a feature that holds commits origin's feature lacks
    while origin's feature holds commits the local one lacks;
    the user keeps them on a branch and moves feature back.
    at: the feature worktree, or None."""
    lacked = git(
        "rev-list",
        "--reverse",
        f"refs/heads/{feature}",
        "--not",
        f"refs/remotes/origin/{feature}",
        cwd=primary,
    ).split()
    keep = shlex.join(["git", "-C", str(primary), "branch", f"{feature}-local", feature])
    reset = shlex.join(
        ["git", "-C", str(at), "reset", "--keep", f"origin/{feature}"]
        if at is not None
        else ["git", "-C", str(primary), "branch", "-f", feature, f"origin/{feature}"]
    )
    return (
        f"{feature} and origin/{feature} diverged: {feature} holds {', '.join(c[:12] for c in lacked)}, which "
        f"origin's lacks; the user runs `{keep}` to keep them, then `{reset}` to move {feature} back; their "
        "change comes back through a task"
    )


def follow_origin(
    ws: layout.Workspace,
    repo: str,
    primary: Path,
    feature: str,
    feature_at: Path | None,
    rerun: str,
) -> None:
    """Fetches origin and fast-forwards feature in its feature worktree at feature_at
    where origin's feature is ahead, and matches the repo's shims;
    refuses a feature diverged from origin's.
    A branch origin lacks stays.
    rerun: the command to run again once origin answers."""
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure as error:
        raise Failure(
            f"{one_line(error)}; {feature} stays as it is: run `{rerun}` again once origin answers"
        ) from None
    remote = behind_origin(ws, repo, primary, feature, feature_at)
    if remote is not None:
        move_to(primary, feature, feature_at, remote)
        if failed := workspace.match_shims(ws, [repo]):
            raise Failure("; ".join(failed))


def behind_origin(
    ws: layout.Workspace, repo: str, primary: Path, feature: str, at: Path | None
) -> str | None:
    """Origin's ref of feature where origin's branch is ahead of the local one;
    None where either lacks the branch or the local one is level or ahead.
    Refuses a feature diverged from origin's,
    and a feature worktree at at (None for none) that check_feature_worktree refuses."""
    remote, local = f"refs/remotes/origin/{feature}", f"refs/heads/{feature}"
    if (
        not has_ref(primary, remote)
        or not has_ref(primary, local)
        or is_ancestor(primary, remote, local)
    ):
        return None
    if not is_ancestor(primary, local, remote):
        raise Failure(diverged(primary, feature, at))
    if at is not None:
        check_feature_worktree(ws, repo, feature)
    return remote


def move_to(primary: Path, feature: str, at: Path | None, remote: str) -> None:
    if at is not None:
        shown(*FOLLOW, remote, cwd=at, echo=True)
        return
    shown(
        "update-ref",
        f"refs/heads/{feature}",
        git("rev-parse", remote, cwd=primary),
        git("rev-parse", f"refs/heads/{feature}", cwd=primary),
        cwd=primary,
        echo=True,
    )


def origin_moved(primary: Path, feature: str, parent: str) -> bool:
    """Whether origin's feature, as the failed push fetched it, holds commits parent lacks."""
    remote = f"refs/remotes/origin/{feature}"
    return has_ref(primary, remote) and not is_ancestor(primary, remote, parent)


def unmoved(
    primary: Path, feature: str, feature_at: Path, commit: str, error: object, rerun: str
) -> str:
    """rerun: the command that finishes the task commit."""
    held = f"{one_line(error)}; origin/{feature} holds the commit {commit[:12]}"
    if git(
        "rev-list",
        "-1",
        f"refs/heads/{feature}",
        "--not",
        f"refs/remotes/origin/{feature}",
        cwd=primary,
    ):
        return f"{held}: {diverged(primary, feature, feature_at)}; then run `{rerun}`"
    return (
        f"{held}, and {feature} stays behind origin/{feature}: the user clears what blocks the fast-forward in "
        f"{feature_at}, then run `{rerun}`"
    )


def check_owner(ws: layout.Workspace, repo: str, feature: str, writer: Writer) -> None:
    """Refuses, with the agents' app,
    a feature whose issue's Owner line names another orchestrator than this workspace's.
    An unread issue warns and the push goes on."""
    if not writer.author:
        return
    try:
        refusal = tracking.owned_branch(ws, repo, feature)
    except items.Failure:  # the workspace's ID is damaged
        raise
    except (config.ConfigError, layout.LayoutError, provider.HostError, Failure) as error:
        print(
            f"epc: the Owner line of {feature} went unread: {error}; going on as its owner",
            flush=True,
        )
        return
    if refusal:
        raise Failure(refusal)


def pushed(primary: Path, feature: str, commit: str) -> bool:
    ref = f"refs/remotes/origin/{feature}"
    return has_ref(primary, ref) and is_ancestor(primary, commit, ref)


def unpushed(primary: Path, feature: str) -> bool:
    ref = f"refs/remotes/origin/{feature}"
    return (
        not has_ref(primary, ref)
        or git("rev-list", "-1", f"refs/heads/{feature}", "--not", ref, cwd=primary) != ""
    )


def task_commit(
    ws: layout.Workspace, repo: str, feature: str, task: layout.Task, rerun: str
) -> str | None:
    """The newest commit on the first parents of feature in ws's repo,
    past the branch it merges into and its base (holding_refs), holding task's Task: trailer,
    a squash-merged PR's commits left out; unread merged PRs refuse, naming rerun.
    Else, after a fetch, that commit of origin's feature where it makes the change of task's branch
    (is_own): this workspace's task commit whose local move failed.
    None where none is found or the repo lacks the branch."""
    primary = layout.path(ws, repo)
    if not has_ref(primary, f"refs/heads/{feature}"):
        return None
    refs = holding_refs(primary, repo, feature, None)[0]

    def held(remote: str | None = None) -> list[str]:
        try:
            commits = tracking.task_commits(ws, repo, refs, feature, remote, task)
        except provider.HostError as error:
            raise Failure(
                f"the merged PRs of {repo} went unread: {one_line(error)}; run `{rerun}` again"
            ) from None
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


@contextlib.contextmanager
def finishing(
    ws: layout.Workspace, repo: str, feature: str, task: str, rerun: str
) -> Generator[None]:
    """Keeps task's worktree to one finish until the block ends; the system ends a killed one's.
    Refuses where another holds it; a worktree that is gone needs none."""
    checkout = layout.path(ws, repo, feature, task)
    admin = live_record(checkout)
    if admin is None:
        yield
        return
    with open(admin / FINISHING, "a") as handle:
        try:
            free = lock.try_lock(handle.fileno(), admin / FINISHING)
        except lock.Refusal:
            raise Failure(
                f"the file system of {admin} takes no lock; move the workspace to a local folder"
            ) from None
        if not free:
            raise Failure(
                f"another finish of {task} is at work in {checkout}; once it ends, run `{rerun}` again"
            )
        yield


def squash_task(
    ws: layout.Workspace,
    task: layout.Task,
    message: str,
    feature: str,
    opening: tracking.Opening | None = None,
) -> int:
    """Commits task on its feature branch as one commit with the trailer Task: #<n>.<k>.
    Where the task's checkout names a check.feature, one check turn spans finish_steps.
    Refuses a feature another orchestrator owns (check_owner).
    Opens the feature's PR where it has none, a patch's without the issue, with opening as its body.
    A repo without origin, or a waiting writer, commits locally.
    A failure puts the task worktree back on its branch (put_back)
    and leaves the feature branch unchanged,
    unless origin holds the task commit:
    then the task worktree stays at it for the finish that removes it.
    Prints each git command that changes a ref, the index or a worktree."""
    repo = task_repo(ws, feature, task)
    primary = layout.path(ws, repo)
    checkout = layout.path(ws, repo, feature, task)
    branch = task_branch(feature, task)
    rerun = tracking.finish_command(
        task,
        feature,
        tracking.MESSAGE,
        tracking.SECTIONS if opening else None,
        opening.given if opening else None,
    )
    paragraphs = [message, f"Task: {task.name}"]
    errors = (
        commit_message.check("\n\n".join(paragraphs))
        if (checkout / layout.CONFIG).is_file()
        else []
    )
    if errors:
        raise Failure(f"the commit message fails its check: {'; '.join(errors)}")
    if not has_ref(primary, f"refs/heads/{branch}"):
        raise Failure(f"{repo} holds no branch {branch}")
    check_held(primary, checkout, feature, branch)
    if is_detached(checkout):
        # finish_steps takes it back, once in the check turn.
        check_feature_worktree(ws, repo, feature)
    else:
        check_worktrees(ws, repo, feature, checkout)
    if not git(
        "diff", "--stat", task_start(primary, feature, branch), f"refs/heads/{branch}", cwd=primary
    ):
        raise Failure(f"{branch} holds no changes to commit onto {feature}")
    pulls = open_pulls(ws, repo, feature, warn=False)
    check_draft(pulls, rerun)
    author = writer_of(ws, repo, rerun)
    remote = has_origin(primary) and not author.waiting
    head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    report = Report()
    try:
        commit = run_held(
            commands_at(ws, repo, checkout).check_feature,
            ws,
            checkout,
            report,
            finish_steps,
            repo=repo,
            task=task,
            feature=feature,
            paragraphs=paragraphs,
            rerun=rerun,
            opened=[pull.number for pull in pulls],
        )
    except BaseException as error:
        built, held = report.values.get("built"), report.values.get("commit")
        left = ""
        if built and not (held and pushed(primary, feature, held)):
            left = put_back(primary, checkout, feature, branch, held or built)
        then = f"; {left}" if left else ""
        if isinstance(error, TurnRefused):
            raise Failure(
                f"{error}; {feature} stays at {head[:12]}; run `{rerun}` again{then}"
            ) from None
        if isinstance(error, StepsEnded):
            now = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
            raise Failure(
                f"{error}; {feature} is at {now[:12]}; run `{rerun}` again{then}"
            ) from None
        if left and isinstance(error, Failure):
            raise Failure(f"{error}{then}") from None
        if left:
            print(f"epc: {left}", file=sys.stderr, flush=True)
        raise
    return after_squash(
        ws,
        repo,
        feature,
        task,
        commit,
        tracking.summary(message),
        opening,
        not remote and has_origin(primary),
        author,
    )


def finish_steps(
    ws: layout.Workspace,
    report: Report,
    repo: str,
    task: str,
    feature: str,
    paragraphs: list[str],
    rerun: str,
    opened: list[int],
) -> str:
    """Builds the task commit on the feature's head, checks it,
    pushes it and fast-forwards the feature worktree; returns the commit.
    A feature that moves during the build, locally or on origin,
    takes one rebuild onto its new head.
    opened: the numbers of the feature's PRs open as the finish began.
    A failure leaves the task worktree as it is, for the caller to put back:
    report holds built from the switch to that commit on, and commit once the check passed."""
    # A check turn runs these steps in another process, which gets task as plain JSON text.
    task = layout.Task(task)
    primary = layout.path(ws, repo)
    checkout, feature_at = layout.path(ws, repo, feature, task), layout.path(ws, repo, feature)
    branch = task_branch(feature, task)
    check_stayed(primary, checkout, branch, went(checkout, rerun))
    # The finish ahead removes the task folder after its turn.
    if task_commit(ws, repo, feature, task, rerun):
        raise Failure(went(checkout, rerun))
    check_held(primary, checkout, feature, branch)
    take_back(primary, checkout, feature, branch, rerun)
    check_worktrees(ws, repo, feature, checkout)
    author = writer_of(ws, repo, rerun)
    remote = has_origin(primary) and not author.waiting
    author.at_work = functools.partial(check_at_work, ws, repo, feature, task, opened, rerun)
    for rebuild in (False, True):
        if remote:
            follow_origin(ws, repo, primary, feature, feature_at, rerun)
        author.at_work()
        head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
        try:
            commit, tree = build(
                ws, report, repo, primary, checkout, feature, head, branch, paragraphs, author
            )
        except (TurnRefused, Disturbed) as error:
            raise Failure(f"{error}; {feature} stays at {head[:12]}; run `{rerun}` again") from None
        except Failure as error:
            raise Failure(
                f"{error}; {feature} stays at {head[:12]}: merge {feature} into {branch} in {checkout}, "
                f"fix the failure there, then run `{rerun}` again"
            ) from None
        report.note(commit=commit)
        git(
            "config",
            f"branch.{branch}.{BUILT_KEY}",
            f"{commit} {report.values['tip']}",
            cwd=primary,
        )
        try:
            settle(ws, repo, feature, task, head, commit, remote, author, rerun)
            break
        except Moved as error:
            if rebuild:
                detail = f": {error.detail}" if error.detail else ""
                raise Failure(
                    f"{error.ref} moved again after the rebuild{detail}; {feature} stays at "
                    f"{git('rev-parse', f'refs/heads/{feature}', cwd=primary)[:12]}, the task in "
                    f"{checkout}: run `{rerun}` again"
                ) from None
            left = put_back(primary, checkout, feature, branch, commit)
            report.note(built=None, commit=None)
            if left:
                raise Failure(
                    f"{error}; {feature} stays at {head[:12]}; {left}; then run `{rerun}` again"
                ) from None
            print(f"epc: {error}; building the task again onto its new head", flush=True)
    # The commit's hook may stage files the check never read.
    if git("rev-parse", f"{commit}^{{tree}}", cwd=checkout) == tree:
        record_passed(ws, repo, feature, checkout, commit)
    print(f"epc: committed task {task} onto {feature} as {commit[:12]}", flush=True)
    return commit


def settle(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task,
    head: str,
    commit: str,
    remote: bool,
    writer: Writer,
    rerun: str,
) -> None:
    """Moves feature of ws's repo from head to commit, the task commit built on head.
    Raises Moved where feature, or origin's on a refused push, moved off head.
    A refused push, or one stopped before origin (Unpushed), fails naming rerun.
    A fast-forward that fails after the push names the command that finishes task (unmoved)."""
    primary, feature_at = layout.path(ws, repo), layout.path(ws, repo, feature)
    if git("rev-parse", f"refs/heads/{feature}", cwd=primary) != head:
        raise Moved(feature)
    checkout = layout.path(ws, repo, feature, task)
    fix = f"take it out of the files in {checkout} and commit there, or out of the -m message"
    check_private(ws, primary, commit, fix, f"then run `{rerun}` again")
    if remote:
        error = push_commit(ws, repo, feature, commit, writer)
        if isinstance(error, Unpushed):
            raise Failure(
                f"{one_line(error)}; {feature} and the task stay as they were: fix the failure, then run "
                f"`{rerun}` again"
            )
        if error and origin_moved(primary, feature, head):
            raise Moved(f"origin/{feature}", one_line(error))
        if error:
            raise Failure(
                f"{one_line(error)}; {feature} and the task stay as they were: once origin takes the "
                f"push, run `{rerun}` again"
            )
    try:
        shown(*FOLLOW, commit, cwd=feature_at, echo=True)
    except Failure as error:
        if not remote and git("rev-parse", f"refs/heads/{feature}", cwd=primary) != head:
            raise Moved(feature, one_line(error)) from None
        if not remote:
            raise Failure(
                f"{one_line(error)}; {feature} stays at {head[:12]}: the user clears what blocks the "
                f"fast-forward in {feature_at}, then run `{rerun}` again"
            ) from None
        raise Failure(
            unmoved(
                primary, feature, feature_at, commit, error, tracking.finish_command(task, feature)
            )
        ) from None


def check_private(
    ws: layout.Workspace, primary: Path, commit: str, fix: str, then: str, held_then: str = ""
) -> None:
    """Refuses commit, about to move a feature, where it holds a private term,
    or a commit under it that origin lacks does; without origin, only commit is read.
    held_then: the rerun for a term under commit, where then does not serve."""
    parents = git("rev-list", "--parents", "-n", "1", commit, cwd=primary).split()[1:]
    found = []
    if has_origin(primary):
        found = privacy.refusals(primary, parents, HELD_FIX, held_then or then, workspace=ws.root)
    found = found or privacy.refusals(primary, [commit], fix, then, parents, ws.root)
    if found:
        raise Failure("\n".join(found))


def finish_squashed(
    ws: layout.Workspace,
    repo: str,
    task: layout.Task,
    feature: str,
    commit: str,
    opening: tracking.Opening | None = None,
) -> int:
    """Finishes task of ws's repo, on feature as commit already, committing nothing again."""
    primary = layout.path(ws, repo)
    print(f"epc: task {task} is on {feature} as {commit[:12]} already")
    title = tracking.summary(
        git("log", "-1", "--no-show-signature", "--format=%B", commit, cwd=primary)
    )
    rerun = tracking.finish_command(
        task,
        feature,
        None,
        tracking.SECTIONS if opening else None,
        opening.given if opening else None,
    )
    writer, opened = writer_of(ws, repo, rerun), []
    if has_origin(primary) and not writer.waiting:
        follow_origin(ws, repo, primary, feature, layout.path(ws, repo, feature), rerun)
        if unpushed(primary, feature):
            opened = check_at_work(ws, repo, feature, task, opened, rerun)
    writer.at_work = functools.partial(check_at_work, ws, repo, feature, task, opened, rerun)
    pushing = unpushed(primary, feature)
    return after_squash(ws, repo, feature, task, commit, title, opening, pushing, writer)


def after_squash(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task,
    commit: str,
    title: str,
    opening: tracking.Opening | None,
    pushing: bool,
    writer: Writer,
) -> int:
    """Finishes a task commit as writer does.
    A waiting writer skips the push and the host steps.
    Returns the exit status; a failure raises, naming the epc task finish that redoes it."""
    rerun = tracking.finish_command(
        task,
        feature,
        None,
        tracking.SECTIONS if opening else None,
        opening.given if opening else None,
    )
    if writer.waiting:
        held = (
            f"{feature} stays unpushed, and its task's line and PR wait"
            if pushing
            else f"the task's line and PR of {feature} wait"
        )
        failed = [writer.waits(held, rerun, " again")]
    elif pushing:
        failed = push(
            ws,
            repo,
            feature,
            f"the push of {feature} waits, its task's line and PR with the push: run `{rerun}` again",
            writer,
        )
    else:
        failed = []
    if not failed:
        tracking.finish(ws, repo, feature, task, commit, title, opening, rerun)
    # A finish killed during its removal may leave the task's branch alone, or an empty folder.
    folder = layout.path(ws, repo, feature, task).parent
    remove_empty(folder, ws.root)
    if folder.exists() or tip_of(layout.path(ws, repo), task_branch(feature, task)) is not None:
        try:
            judged = check_late(ws, repo, feature, task, commit)
            remove_folders(ws, [feature], rerun, task, echo=True, squashed=judged)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0


@functools.lru_cache(maxsize=None)
def pulls_session(host: provider.GitHub, root: Path) -> provider.Session:
    """The session of each read of a feature's PRs in this process.
    The session holds the authors' permissions, so a later read asks only for the PRs."""
    return provider.session_of(host, root)


def open_pulls(
    ws: layout.Workspace, repo: str, feature: str, warn: bool = True
) -> list[provider.Details]:
    """The open PRs of feature in ws's repo by a core author, oldest first.
    Empty for a repo without a provider, and for a host that leaves them unread,
    which warns where warn."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return []
    try:
        session = pulls_session(host, ws.root)
        return [
            pull for pull in session.head_pulls(own, feature, "open") if session.trusted_open(pull)
        ]
    except provider.HostError as error:
        if warn:
            warn_unread(feature, one_line(error))
        return []


def warn_unread(feature: str, reason: str) -> None:
    """Prints once a feature: a command reads its PRs more than once."""
    if feature in WARNED:
        return
    WARNED.add(feature)
    print(f"epc: the PR of {feature} went unread: {reason}; going on without its state", flush=True)


def check_draft(pulls: list[provider.Details], rerun: str, cwd: str | Path | None = None) -> None:
    """Refuses where one of pulls, the open PRs of a feature, is ready,
    naming epc pr draft and rerun."""
    ready = next((pull for pull in pulls if pull.state == "open"), None)
    if ready is not None:
        raise Failure(
            f"{ready.reference} is ready; run `epc pr draft {items.fix_item(ready, cwd or Path.cwd())}`, "
            f"then `{rerun}` again"
        )


def check_at_work(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task | None,
    opened: Sequence[int],
    rerun: str,
) -> list[int]:
    """Refuses a push to a feature whose PR is ready, or merged with none open:
    the push would make its deleted branch again.
    opened: the numbers of the PRs open as the command began; refuses where none is open now.
    A new branch may reuse a merged one's name: a merged PR is the feature's
    where it was open then, names the issue of task or, for a patch, has the branch's head.
    task: None for a merge, which knows only the first.
    Unread PRs warn. Returns the numbers of the open PRs."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return []
    try:
        session = pulls_session(host, ws.root)
        found = session.head_pulls(own, feature)
        pulls = [pull for pull in found if session.trusted(own, pull.author)]
    except provider.HostError as error:
        warn_unread(feature, one_line(error))
        return list(opened)
    now = [pull for pull in pulls if pull.state in ("open", "draft")]
    check_draft(now, rerun)
    head = git("rev-parse", f"refs/heads/{feature}", cwd=layout.path(ws, repo))
    for pull in [] if now else pulls:
        named = membership.feature_named(pull)
        if pull.state == "merged" and (
            pull.number in opened
            or (task and named and membership.key(named) == (own.lower(), task.number))
            or (task and task.patch and pull.sha == head)
        ):
            raise Failure(f"{pull.reference}, the PR of {feature}, merged; {NEW_BRANCH}")
    if opened and not now:
        raise Failure(
            f"{own}#{opened[-1]}, the PR of {feature}, closed meanwhile; "
            f"once the user reopens it, run `{rerun}` again"
        )
    return [pull.number for pull in now]


class Unread(Failure):
    """The host, an origin or a base went unread; a rerun may succeed.
    error: the host's, None for an origin."""

    def __init__(self, message: str, error: provider.HostError | None = None) -> None:
        super().__init__(message)
        self.error = error


class BaseUnread(Unread):
    """The host went unread where the base of a feature was read."""

    def __init__(self, message: str, feature: str, why: str, error: provider.HostError) -> None:
        super().__init__(message, error)
        self.feature, self.why = feature, why


def merge_base_of(
    ws: layout.Workspace,
    repo: str,
    primary: Path,
    feature: str,
    base: str | None,
    pulls: list[provider.Details],
) -> tuple[str, str]:
    """(the base's branch name, its ref) to merge into feature: base,
    else the branch the feature's PR targets, else the base the branch holds,
    else origin's default branch.
    A held base whose feature merged gives way to that feature's base (tracking.feature_base);
    a host failure there refuses, naming the rerun with the base given."""
    base = base or (pulls[-1].base if pulls else None)
    if not base:
        base = branch_config(primary, feature, BASE_KEY)
        try:
            base = base and tracking.feature_base(ws, repo, feature) or base
        except provider.HostError as error:
            assert base
            raise BaseUnread(
                f"the base of {feature} went unread: {one_line(error)}; run "
                f"`epc worktree merge {shlex.quote(feature)} {shlex.quote(base)} --repo {repo}` "
                "to merge the held base, or name another",
                feature,
                one_line(error),
                error,
            ) from None
    return base_of(primary, repo, base) if base else default_base(primary, repo)


# git reads replacement refs under here only where replacing names a folder of it.
SQUASHED = "refs/epicycle/squashed/"
REPLACINGS = itertools.count()
DAY = 86400


def known_parents(primary: Path, commits: Sequence[str]) -> dict[str, list[str]]:
    """commit -> its parents, for each of commits that the primary holds."""
    if not commits:
        return {}
    args = ("--no-walk", "--parents", "--ignore-missing")
    lines = git("rev-list", *args, *commits, cwd=primary).splitlines()
    return {commit: parents for commit, *parents in map(str.split, lines)}


def squash_parents(primary: Path, commits: Sequence[str], held: Sequence[str]) -> dict[str, str]:
    """commit -> its parent, for each of commits that has one and that a ref of held holds."""
    known = known_parents(primary, commits)
    single = {commit: parents[0] for commit, parents in known.items() if len(parents) == 1}
    if not single:
        return {}
    unheld = set(git("rev-list", *single, "--not", *held, cwd=primary).split())
    return {commit: parent for commit, parent in single.items() if commit not in unheld}


def commits_past(primary: Path, heads: Sequence[str], ref: str) -> dict[str, set[str]]:
    """head -> the commits it holds that ref lacks."""
    if not heads:
        return {}
    lines = git("rev-list", "--parents", *heads, "--not", ref, cwd=primary).splitlines()
    parents = {commit: rest for commit, *rest in map(str.split, lines)}
    past = {}
    for head in heads:
        past[head], ahead = set(), [head]
        while ahead:
            commit = ahead.pop()
            if commit in parents and commit not in past[head]:
                past[head].add(commit)
                ahead += parents[commit]
    return past


class Squash(NamedTuple):
    """A squash-merged PR, as counted_squashes finds it."""

    commit: str
    parents: list[str]  # to read the commit with: its own, then the PR's head
    shared: set[str]  # the commits past the default branch that the PR's head and the sides hold
    pull: provider.Details


def counted_squashes(ws: layout.Workspace, repo: str, *sides: str) -> list[Squash]:
    """Each PR squash-merged into origin's default branch that a merge of sides must know:
    a side holds the squash commit, and the PR's head shares a commit with sides.
    Fetches such a head the primary lacks, raising Unread where that fails.
    A side naming no commit is left out.
    None without an origin that a provider serves,
    or where the primary never fetched the default branch. Raises HostError and Failure."""
    primary = layout.path(ws, repo)
    host, own = tracking.served(ws, repo)
    held = [side for side in sides if has_commit(primary, side)]
    if host is None or not held or not has_origin(primary):
        return []
    session = provider.session_of(host, ws.root)
    default = default_branch("origin", cwd=primary) or session.default_branch(own)
    ref = f"refs/remotes/origin/{default}"
    if not has_ref(primary, ref):
        return []
    log = git("log", "--no-show-signature", "--format=%H %ct", *held, "--not", ref, cwd=primary)
    outside = dict(line.split() for line in log.splitlines())
    if not outside:
        return []
    # A day's margin for the clock that dated the commit.
    oldest = min(map(int, outside.values())) - DAY
    since = datetime.datetime.fromtimestamp(oldest, datetime.timezone.utc)
    tip = git("rev-parse", ref, cwd=primary)
    pulls = [
        pull
        for pull in session.merged_pulls(own, default, tip, since.strftime(provider.STAMP))
        if pull.merge_commit_sha not in ("", pull.sha)
    ]
    parents = squash_parents(primary, [pull.merge_commit_sha for pull in pulls], held)
    found = [
        (pull, parents[pull.merge_commit_sha]) for pull in pulls if pull.merge_commit_sha in parents
    ]
    heads = [pull.sha for pull, _ in found]
    known = known_parents(primary, heads)
    missing = [f"pull/{pull.number}/head" for pull, _ in found if pull.sha not in known]
    if missing:
        try:
            git("fetch", "-q", "--no-write-fetch-head", "origin", *missing, cwd=primary)
        except Failure as error:
            raise Unread(f"origin of {repo} went unread: {one_line(error)}") from None
    past = commits_past(primary, heads, ref)
    squashes = []
    for pull, parent in found:
        shared = outside.keys() & past[pull.sha]
        if shared:
            squashes.append(Squash(pull.merge_commit_sha, [parent, pull.sha], shared, pull))
    return squashes


NEW_BRANCH = (
    "bring reverted work back with the Revert button of the PR that reverted it, "
    "and put other work on a new branch: run `epc worktree add <branch>`"
)


def finished(
    ws: layout.Workspace, repo: str, branch: str, tip: str, fix: str = NEW_BRANCH
) -> str | None:
    """Why branch takes no merge and goes into none, with fix: its PR was squash-merged,
    and tip, its head, holds commits of that PR past the default branch.
    None for a branch that goes on. Raises HostError and Failure."""
    default = default_branch("origin", cwd=layout.path(ws, repo))
    for squash in counted_squashes(ws, repo, tip, f"refs/remotes/origin/{default}"):
        pull = squash.pull
        if pull.head == branch and not pull.fork:
            return f"{branch} holds the commits of {pull.reference}, its squash-merged PR; {fix}"
    return None


def lasting_base(ws: layout.Workspace, repo: str, name: str, ref: str) -> tuple[str, str]:
    """The base (its branch name, its ref), a finished one giving way to the default branch."""
    gone = finished(ws, repo, name, ref)
    return default_base(layout.path(ws, repo), repo) if gone else (name, ref)


@contextlib.contextmanager
def replacing(primary: Path, squashes: list[Squash]) -> Generator[dict[str, str]]:
    """The variables under which git reads each of squashes (counted_squashes) as a merge commit,
    for the span of the block; none for no squashes.
    The replacement refs sit in a folder of this process, gone with the block;
    the next block drops those a killed process left."""
    if not squashes:
        yield {}
        return
    for name in replacement_refs(primary, SQUASHED):
        pid = int(name.removeprefix(SQUASHED).split("-")[0])
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            git("update-ref", "-d", name, cwd=primary)
        except PermissionError:
            pass
    folder = f"{SQUASHED}{os.getpid()}-{next(REPLACINGS)}/"
    env = {"GIT_REPLACE_REF_BASE": folder}
    try:
        for squash in squashes:
            args = ["--graft", squash.commit, *squash.parents]
            shown("replace", "-f", *args, cwd=primary, echo=False, env=env)
        first = squashes[0].commit
        if len(git("rev-list", "--parents", "-n", "1", first, cwd=primary, env=env).split()) != 3:
            raise Failure(
                f"git reads no replacement in {primary}; unset GIT_NO_REPLACE_OBJECTS and "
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
    a squash-merged PR's commits counting as merged. Raises HostError and Failure."""
    primary = layout.path(ws, repo)
    sides = (pull.sha, f"refs/remotes/origin/{pull.base}", pull.base_sha)
    with replacing(primary, counted_squashes(ws, repo, *sides)) as env:
        return stale_base(primary, pull.sha, pull.base, pull.base_sha, env=env)


def lacked_squashes(ws: layout.Workspace, repo: str, pull: provider.Details) -> list[str]:
    """The squash commits the base of pull holds and its head lacks,
    each of a PR whose commits the head holds. None where the primary lacks the head or base.
    Raises HostError and Failure."""
    primary, base = layout.path(ws, repo), f"refs/remotes/origin/{pull.base}"
    if not (has_commit(primary, pull.sha) and has_ref(primary, base)):
        return []
    return [
        squash
        for squash, _, shared, _ in counted_squashes(ws, repo, pull.sha, base)
        if is_ancestor(primary, squash, base)
        and not is_ancestor(primary, squash, pull.sha)
        # A shared commit the head holds.
        and shared - set(git("rev-list", *shared, "--not", pull.sha, cwd=primary).split())
    ]


def merge_message(base: str, feature: str) -> str:
    return f"Merge branch '{base}' into {feature}"


def merge(
    feature: str,
    base: str | None = None,
    repos: Sequence[str] = (),
    resume: bool = False,
    cwd: str | Path | None = None,
    abort: bool = False,
    clean_only: bool = False,
) -> int:
    """Takes base's new commits into feature as one --no-ff merge, finished as commit_merge does.
    A clean merge runs no check.feature; resume runs it.
    A conflict stops with the task worktree holding the merge, its base's lines shown.
    resume checks and finishes the merge committed there; abort drops it (abort_merge).
    The merge has no line on the feature issue: its commit carries no Task trailer.
    A feature holding base already, its head a merge on no ref of origin, is pushed:
    the push of a finished merge, redone.
    clean_only refuses, before anything changes, a base whose merges conflict with feature.
    Refuses a missing or unclean feature worktree before the task is cut.
    Where the feature worktree, or for resume the task worktree, names a check.feature,
    one check turn spans the steps from the read of the feature's head to its fast-forward."""
    ws = load(cwd)
    if clean_only and (resume or abort):
        raise Failure("--clean-only takes a new merge, not --continue or --abort")
    if resume or abort:
        if base is not None or repos:
            raise Failure(f"--{'continue' if resume else 'abort'} takes only the feature branch")
        if abort:
            return abort_merge(ws, feature)
        repo = task_repo(ws, feature, MERGE_TASK)
        rerun = continue_command(feature)
        check_draft(open_pulls(ws, repo, feature, warn=False), rerun, cwd)
        author = writer_of(ws, repo, rerun)
        check_continue(ws, repo, feature)
        checkout = layout.path(ws, repo, feature, MERGE_TASK)
        command = commands_at(ws, repo, checkout).check_feature
        merged = merge_turn(command, ws, repo, feature, checkout, continue_steps, rerun)
        return after_merge(ws, repo, feature, merged, author)
    chosen = chosen_repos(ws, list(repos), cwd or Path.cwd())
    if len(chosen) > 1:
        raise Failure(f"a merge changes one repo; name one of {', '.join(chosen)}")
    repo = chosen[0]
    primary = layout.path(ws, repo)
    check_merging(ws, repo, feature)
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(
            f"{repo} holds no branch {feature}; run `epc worktree add {feature} --repo {repo}`"
        )
    rerun = shlex.join(
        [
            "epc",
            "worktree",
            "merge",
            feature,
            *([base] if base else []),
            *(["--clean-only"] if clean_only else []),
            "--repo",
            repo,
        ]
    )
    check_draft(open_pulls(ws, repo, feature, warn=False), rerun, cwd)
    author = writer_of(ws, repo, rerun)
    feature_at = layout.path(ws, repo, feature)
    command, start = None, primary
    if (feature_at / ".git").exists():
        command, start = commands_at(ws, repo, feature_at).check_feature, feature_at
    merged = merge_turn(
        command,
        ws,
        repo,
        feature,
        start,
        merge_base_steps,
        rerun,
        base=base,
        clean_only=clean_only,
    )
    return after_merge(ws, repo, feature, merged, author)


def check_merging(ws: layout.Workspace, repo: str, feature: str) -> bool:
    """Refuses a merge into feature under way.
    Returns whether a stopped run left something to drop:
    a merge branch feature holds, its worktree gone or clean with no merge begun, or peers alone.
    A removal unlocks a peer first, so any detached worktree counts as one."""
    branch, primary = task_branch(feature, MERGE_TASK), layout.path(ws, repo)
    ref, checkout = f"refs/heads/{branch}", layout.path(ws, repo, feature, MERGE_TASK)
    others = {name: layout.path(ws, name, feature, MERGE_TASK) for name in ws.repos if name != repo}
    held = {name: target for name, target in others.items() if (target / ".git").exists()}
    peers = all(map(is_detached, held.values()))
    begun = has_ref(primary, ref)
    if not begun and not (held and peers):
        return False
    unfinished(primary, checkout)
    stopped = not begun or (
        peers
        and is_ancestor(primary, ref, f"refs/heads/{feature}")
        and (
            not (checkout / ".git").exists()
            or on_target(primary, branch, checkout)
            and not in_progress(checkout, "MERGE_HEAD")
            and not uncommitted_lines(checkout)
        )
    )
    if not stopped:
        raise Failure(
            f"{repo} holds {branch}, a merge under way; {task_fixes(MERGE_TASK, feature)}"
        )
    for name, target in held.items():
        unfinished(layout.path(ws, name), target)
        check_peer(target)
    return True


def merge_turn(
    command: str | None,
    ws: layout.Workspace,
    repo: str,
    feature: str,
    checkout: Path,
    steps: Callable[..., Value],
    rerun: str,
    **args: object,
) -> Value:
    """run_held for a base merge.
    A refusal by the lock names the feature's head and rerun.
    Steps that end without an error name the head, and rerun or, where the merge's branch exists,
    the commands that continue or drop the merge."""
    primary = layout.path(ws, repo)
    head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    try:
        return run_held(
            command,
            ws,
            checkout,
            Report(),
            steps,
            repo=repo,
            feature=feature,
            rerun=rerun,
            **args,
        )
    except TurnRefused as error:
        raise Failure(f"{error}; {feature} stays at {head[:12]}; run `{rerun}` again") from None
    except StepsEnded as error:
        now = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
        merging = has_ref(primary, f"refs/heads/{task_branch(feature, MERGE_TASK)}")
        fix = task_fixes(MERGE_TASK, feature) if merging else f"run `{rerun}` again"
        raise Failure(f"{error}; {feature} is at {now[:12]}; {fix}") from None


def merge_base_steps(
    ws: layout.Workspace,
    report: Report,
    repo: str,
    feature: str,
    base: str | None,
    clean_only: bool,
    rerun: str,
) -> dict[str, Any] | None:
    """The steps of a new merge, to the feature worktree's fast-forward;
    returns as commit_merge does.
    None too where the feature held base already and was pushed."""
    primary = layout.path(ws, repo)
    branch = task_branch(feature, MERGE_TASK)
    if check_merging(ws, repo, feature):
        drop_merge(ws, [repo], feature)
    pulls = open_pulls(ws, repo, feature)
    check_draft(pulls, rerun)
    author, opened = writer_of(ws, repo, rerun), [pull.number for pull in pulls]
    at_work = functools.partial(check_at_work, ws, repo, feature, None, opened)
    if has_origin(primary) and not author.waiting:
        follow_origin(ws, repo, primary, feature, layout.path(ws, repo, feature), rerun)
    elif has_origin(primary):
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    name, named = merge_base_of(ws, repo, primary, feature, base, pulls)
    head = f"refs/heads/{feature}"
    try:
        if not base:
            name, named = lasting_base(ws, repo, name, named)
        # One commit from here on: another epc's fetch may move the ref.
        ref = git("rev-parse", "--verify", f"{named}^{{commit}}", cwd=primary)
        default = default_branch("origin", cwd=primary)
        way_on = f"run `{shlex.join(['epc', 'worktree', 'merge', feature, str(default), '--repo', repo])}`"
        if is_ancestor(primary, f"refs/remotes/origin/{default}", head):
            way_on = f"{feature} holds {default} already, so it needs no merge"
        refused = finished(ws, repo, feature, head) or finished(ws, repo, name, ref, way_on)
        squashes = counted_squashes(ws, repo, head, ref)
    except (provider.HostError, Failure) as error:
        raise Failure(
            f"the merged PRs of {repo} went unread: {one_line(error)}; run `{rerun}` again"
        ) from None
    if refused:
        raise Failure(refused)
    if is_ancestor(primary, ref, head):
        merged = len(git("rev-list", "--parents", "-n", "1", head, cwd=primary).split()) == 3
        if (
            not merged
            or not has_origin(primary)
            or not git("rev-list", "-1", head, "--not", "--remotes=origin", cwd=primary)
        ):
            raise Failure(f"{feature} of {repo} holds {name} already; nothing to merge")
        print(f"epc: {feature} of {repo} holds {name} already; pushing {feature}")
        author.at_work = functools.partial(at_work, rerun)
        failed = push_merged(ws, repo, feature, name, author)
        if failed:
            raise Failure("; ".join(failed))
        return None
    with replacing(primary, squashes) as env:
        if not git("rev-list", "-1", ref, "--not", head, cwd=primary, env=env):
            raise Failure(f"{feature} of {repo} holds {name} already; nothing to merge")
        paths = merge_tree(primary, head, ref, env=env)[1] if clean_only else []
    if paths:
        named = ["--repo", repo] if len(ws.repos) > 1 else []
        raise Failure(
            f"{feature}: conflicts with {name} in {some(paths)}; run "
            f"`{shlex.join(['epc', 'worktree', 'merge', feature, *([base] if base else []), *named])}`"
        )
    check_feature_worktree(ws, repo, feature)
    failed = add_task(ws, repo, feature, MERGE_TASK)
    checkout = layout.path(ws, repo, feature, MERGE_TASK)
    if failed:
        raise Failure("; ".join(failed))
    git("config", f"branch.{branch}.{BASE_KEY}", name, cwd=primary)
    git("config", f"branch.{branch}.{BASE_COMMIT_KEY}", ref, cwd=primary)
    then = (
        f"commit it in {checkout}, then run `epc worktree merge --continue {shlex.quote(feature)}`"
    )
    message = merge_message(name, feature)
    try:
        with replacing(primary, squashes) as env:
            shown(
                *CONFLICT_STYLE,
                "merge",
                "-q",
                "--no-ff",
                "--no-commit",
                "-m",
                message,
                ref,
                cwd=checkout,
                echo=True,
                env=env,
            )
    except Failure:
        unmerged = git("diff", "--name-only", "--diff-filter=U", cwd=checkout).splitlines()
        if not unmerged:
            raise
        raise Failure(
            f"merging {name} into {feature} conflicts in {some(unmerged)}; resolve the conflicts, then "
            f"{then}; to drop the merge, run `epc worktree merge --abort {shlex.quote(feature)}`"
        ) from None
    finally:
        git("worktree", "unlock", str(checkout), cwd=primary)
    try:
        shown("commit", "-q", "--no-edit", cwd=checkout, echo=True, env=author.author_env())
    except Failure as error:
        raise Failure(f"{error}; the merge stays: fix the failure, then {then}") from None
    author.at_work = functools.partial(at_work, continue_command(feature))
    return commit_merge(ws, repo, feature, True, author)


def abort_merge(ws: layout.Workspace, feature: str) -> int:
    """Removes the merge's task folder, and with it MERGE_HEAD,
    and its branch in each repo holding that branch, as discard does.
    The folder may outlast the branch: a merge's own removal ends with the peers.
    Refuses where neither is left."""
    branch = task_branch(feature, MERGE_TASK)
    cloned = [repo for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()]
    repos = [repo for repo in cloned if has_ref(layout.path(ws, repo), f"refs/heads/{branch}")]
    if not repos and (layout.task_home(ws, feature) / MERGE_TASK).is_dir():
        repos = cloned[:1]
    if not repos:
        raise Failure(f"no merge into {feature} is under way: no repo holds {branch}")
    drop_merge(ws, repos, feature)
    print(f"epc: dropped the merge into {feature}; {feature} stays as it is")
    return 0


def drop_merge(ws: layout.Workspace, repos: Iterable[str], feature: str) -> None:
    rerun = shlex.join(["epc", "worktree", "merge", "--abort", feature])
    dropping = [(repo, discarding(ws, repo, feature, rerun, MERGE_TASK)) for repo in repos]
    failed = [
        failure for repo, held in dropping for failure in discard(ws, repo, feature, held, rerun)
    ]
    if failed:
        raise Failure("; ".join(failed))


def continue_command(feature: str) -> str:
    return f"epc worktree merge --continue {shlex.quote(feature)}"


def merge_redo(ws: layout.Workspace, repo: str, feature: str, base: str) -> str:
    """The fix that drops the merge and makes it again; a merge made by hand knows no squash."""
    named = ["--repo", repo] if len(ws.repos) > 1 else []
    abort = shlex.join(["epc", "worktree", "merge", "--abort", feature])
    redo = shlex.join(["epc", "worktree", "merge", feature, base, *named])
    return f"run `{abort}`, then `{redo}`"


def check_continue(ws: layout.Workspace, repo: str, feature: str) -> str:
    """Refuses a task or feature worktree unfit to finish the merge; returns the base."""
    checkout = layout.path(ws, repo, feature, MERGE_TASK)
    if in_progress(checkout, "MERGE_HEAD"):
        raise Failure(
            f"{checkout} holds a merge under way; resolve the merge, then run "
            f"`git -C {shlex.quote(str(checkout))} commit --no-edit`"
        )
    check_worktrees(ws, repo, feature, checkout)
    branch = task_branch(feature, MERGE_TASK)
    base = branch_config(layout.path(ws, repo), branch, BASE_KEY)
    if base is None:
        raise Failure(
            f"{branch} of {repo} names no merged base; run "
            f"`epc worktree merge --abort {shlex.quote(feature)}`"
        )
    return base


def continue_steps(
    ws: layout.Workspace, report: Report, repo: str, feature: str, rerun: str
) -> dict[str, Any]:
    """The steps of --continue; returns as commit_merge does."""
    checkout = layout.path(ws, repo, feature, MERGE_TASK)
    again = shlex.join(["epc", "worktree", "merge", feature, "--repo", repo])
    check_stayed(
        layout.path(ws, repo),
        checkout,
        task_branch(feature, MERGE_TASK),
        f"the merge of {checkout} finished or was dropped during the wait; "
        f"to merge a base again, run `{again}`",
    )
    pulls = open_pulls(ws, repo, feature)
    check_draft(pulls, rerun)
    writer, opened = writer_of(ws, repo, rerun), [pull.number for pull in pulls]
    writer.at_work = functools.partial(check_at_work, ws, repo, feature, None, opened, rerun)
    return commit_merge(ws, repo, feature, False, writer)


def commit_merge(
    ws: layout.Workspace, repo: str, feature: str, built: bool, writer: Writer
) -> dict[str, Any]:
    """Moves feature to the merge on its task branch, with writer as the author,
    and returns what after_merge takes: the base, and whether the push is left to it.
    Unless built, takes origin's feature first (follow_origin);
    a merge commit holding the base that feature holds then finishes.
    Refuses unless the branch holds one merge commit on the head of feature
    whose second parent sits on the base commit the merge recorded,
    and, unless built, refuses one whose check fails.
    built: the steps of a new merge just made it, clean, origin's feature taken.
    A push refused where origin's feature moved takes origin's and names the redo.
    Any refusal keeps the task folder.
    A repo without origin, or a waiting writer, merges locally."""
    primary = layout.path(ws, repo)
    checkout, feature_at = (
        layout.path(ws, repo, feature, MERGE_TASK),
        layout.path(ws, repo, feature),
    )
    branch = task_branch(feature, MERGE_TASK)
    base = check_continue(ws, repo, feature)
    ref = branch_config(primary, branch, BASE_COMMIT_KEY) or base_of(primary, repo, base)[1]
    remote = has_origin(primary) and not writer.waiting
    if remote and not built:
        follow_origin(ws, repo, primary, feature, feature_at, continue_command(feature))
    held = git("rev-list", "--parents", "-n", "1", f"refs/heads/{branch}", cwd=primary).split()
    if (
        len(held) == 3
        and is_ancestor(primary, ref, held[0])
        and is_ancestor(primary, held[0], f"refs/heads/{feature}")
    ):
        print(f"epc: {feature} holds the merge of {base} as {held[0][:12]} already")
        return {"base": base, "push": False}
    commits = git(
        "rev-list", "--first-parent", f"refs/heads/{feature}..refs/heads/{branch}", cwd=primary
    ).splitlines()
    merged = commits[-1] if commits else None
    parents = (
        git("rev-list", "--parents", "-n", "1", merged, cwd=primary).split()[1:] if merged else []
    )
    feature_head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    if len(parents) != 2 or parents[0] != feature_head or not is_ancestor(primary, parents[1], ref):
        raise Failure(
            f"{branch} holds no merge of {base} on the head of {feature}; "
            + merge_redo(ws, repo, feature, base)
        )
    if len(commits) > 1:
        assert merged is not None
        raise Failure(
            f"{branch} holds {len(commits)} commits on {feature}, which takes only the merge commit; run "
            f"`git -C {shlex.quote(str(checkout))} reset --soft {merged[:12]} && "
            f"git -C {shlex.quote(str(checkout))} commit --amend --no-edit`"
        )
    commit = commits[0]
    if not built:
        try:
            check_standing(ws, repo, checkout)
        except Failure as error:
            raise Failure(
                f"{error}; {feature} stays as it is: fix it in {checkout}, then run "
                f"`git -C {shlex.quote(str(checkout))} add -A && git -C {shlex.quote(str(checkout))} commit --amend --no-edit`, then "
                f"`epc worktree merge --continue {shlex.quote(feature)}`"
            ) from None
    git_in = f"git -C {shlex.quote(str(checkout))}"
    fix = (
        f"take it out of the files in {checkout}, or out of the message, then run "
        f"`{git_in} add -A && {git_in} commit --amend -m {tracking.MESSAGE}`"
    )
    # The merge sits on the head a rewrite replaces, so it is dropped and made again.
    check_private(
        ws,
        primary,
        commit,
        fix,
        f"then run `{continue_command(feature)}`",
        f"then {merge_redo(ws, repo, feature, base)}",
    )
    commit = authored(checkout, branch, commit, writer, merge_redo(ws, repo, feature, base))
    if remote:
        error = push_commit(ws, repo, feature, commit, writer)
        if isinstance(error, Unpushed):
            raise Failure(
                f"{one_line(error)}; {feature} and the merge in {checkout} stay as they were: fix the failure, then "
                f"run `{continue_command(feature)}` again"
            )
        if error and origin_moved(primary, feature, feature_head):
            follow_origin(ws, repo, primary, feature, feature_at, continue_command(feature))
            raise Failure(
                f"origin/{feature} moved: {one_line(error)}; the merge stays in {checkout}: "
                + merge_redo(ws, repo, feature, base)
            )
        if error:
            raise Failure(
                f"{one_line(error)}; {feature} and the merge in {checkout} stay as they were: once origin "
                f"takes the push, run `{continue_command(feature)}` again"
            )
    try:
        shown(*FOLLOW, commit, cwd=feature_at, echo=True)
    except Failure as error:
        if not remote:
            raise
        raise Failure(
            unmoved(primary, feature, feature_at, commit, error, continue_command(feature))
        ) from None
    if not built:
        record_passed(ws, repo, feature, checkout, commit)
    print(f"epc: merged {base} into {feature} as {commit[:12]}", flush=True)
    return {"base": base, "push": not remote}


def after_merge(
    ws: layout.Workspace, repo: str, feature: str, merged: dict[str, Any] | None, writer: Writer
) -> int:
    """Pushes feature where its steps left that, removes the merge's task folder
    and matches the repo's shims to the files feature now holds.
    merged: commit_merge's value; None for nothing left."""
    if merged is None:
        return 0
    failed = push_merged(ws, repo, feature, merged["base"], writer) if merged["push"] else []
    try:
        remove_folders(ws, [feature], continue_command(feature), MERGE_TASK, echo=True)
    except Failure as error:
        failed.append(str(error))
    failed += workspace.match_shims(ws, [repo])
    if failed:
        raise Failure("; ".join(failed))
    return 0


def push_merged(
    ws: layout.Workspace, repo: str, feature: str, base: str, writer: Writer
) -> list[str]:
    """Pushes feature of ws's repo, holding its merge of base, as writer does.
    Returns the failures, each naming the epc worktree merge that pushes it."""
    rerun = shlex.join(["epc", "worktree", "merge", feature, base, "--repo", repo])
    if writer.waiting:
        return [writer.waits(f"{feature} stays unpushed", rerun)]
    return push(ws, repo, feature, f"run `{rerun}`", writer)


def authored(checkout: Path, branch: str, commit: str, writer: Writer, redo: str) -> str:
    """The commit of branch, the merge into feature checked out at checkout, with writer as author.
    That is commit where commit has that author or writer names none.
    Else a copy made by git commit-tree, keeping tree, parents, message and encoding,
    signed where commit.gpgSign holds, with branch moved to the copy.
    Refuses a merge holding a mergetag header, which the copy drops, naming redo as the fix."""
    held = git("log", "-1", "--format=%an%x00%ae", commit, cwd=checkout).split("\0")
    if not writer.author or held == writer.author:
        return commit
    head, message = raw("cat-file", "commit", commit, cwd=checkout).split(b"\n\n", 1)
    fields = {header.split(b" ", 1)[0]: header for header in re.split(rb"\n(?! )", head)}
    parents = git("rev-list", "--parents", "-n", "1", commit, cwd=checkout).split()[1:]
    if b"mergetag" in fields:
        raise Failure(
            f"{branch} merges a signed tag, whose mergetag header the bot's copy drops; {redo}"
        )
    env = dict(config.project_env(), **writer.author_env())
    signing = (
        subprocess.run(
            ["git", "config", "--type=bool", "commit.gpgSign"],
            cwd=checkout,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
        == "true"
    )
    encoding = fields.get(b"encoding", b"encoding ")[len(b"encoding ") :].decode()
    command = [
        "git",
        *(["-c", f"i18n.commitEncoding={encoding}"] if encoding else []),
        "commit-tree",
        *(["-S"] if signing else []),
        f"{commit}^{{tree}}",
        *(arg for parent in parents for arg in ("-p", parent)),
    ]
    run = subprocess.run(command, cwd=checkout, input=message, capture_output=True, env=env)
    if run.returncode != 0:
        raise Failure(f"{shlex.join(command)}: {run.stderr.decode(errors='replace').strip()}")
    made = run.stdout.decode().strip()
    shown("update-ref", f"refs/heads/{branch}", made, commit, cwd=checkout, echo=True)
    return made


def record_checked(ws: layout.Workspace, repo: str, feature: str, commit: str) -> None:
    git("config", f"branch.{feature}.{CHECKED_KEY}", commit, cwd=layout.path(ws, repo))


def own_pr_check(ws: layout.Workspace, repo: str, checkout: Path) -> str | None:
    """check.pr where checkout's own epicycle.json names it, so that its files hold the command."""
    if not (checkout / layout.CONFIG).is_file():
        return None
    return commands_at(ws, repo, checkout).check_pr


def record_passed(
    ws: layout.Workspace, repo: str, feature: str, checkout: Path, commit: str
) -> None:
    """Records commit, whose files passed checkout's check.feature,
    where that is the check.pr they hold."""
    command = own_pr_check(ws, repo, checkout)
    if command and command == commands_at(ws, repo, checkout).check_feature:
        record_checked(ws, repo, feature, commit)


def check(feature: str, repos: Sequence[str] = (), cwd: str | Path | None = None) -> int:
    """Runs check.pr in the feature worktree of feature,
    recording the head it passed on, read in the check turn, as branch.<feature>.epc-checked.
    Where the repo's own epicycle.json names check.pr and the record holds the head's files,
    records the head and runs nothing.
    Refuses, before any check runs, a worktree missing, detached,
    off feature or holding uncommitted changes, and a config commands_at refuses.
    A repo without check.pr says so and records its head.
    Returns the exit status."""
    ws = load(cwd)
    if repos:
        chosen = chosen_repos(ws, list(repos), cwd or Path.cwd())
    else:
        chosen = [
            repo
            for repo in ws.repos
            if (layout.path(ws, repo) / ".git").is_dir()
            and has_ref(layout.path(ws, repo), f"refs/heads/{feature}")
        ]
    if not chosen:
        raise Failure(f"no repo holds the branch {feature}; run `epc worktree add {feature}`")
    for repo in chosen:
        fix = shlex.join(["epc", "worktree", "add", feature, "--repo", repo])
        if not has_ref(layout.path(ws, repo), f"refs/heads/{feature}"):
            raise Failure(f"{repo} holds no branch {feature}; run `{fix}`")
        check_feature_worktree(ws, repo, feature)
        commands_at(ws, repo, layout.path(ws, repo, feature))
    for repo in chosen:
        primary, at = layout.path(ws, repo), layout.path(ws, repo, feature)
        head = git("rev-parse", "HEAD", cwd=at)
        checked = branch_config(primary, feature, CHECKED_KEY)
        if checked and own_pr_check(ws, repo, at) and same_files(primary, checked, head):
            record_checked(ws, repo, feature, head)
            print(
                f"epc: {feature} of {repo} passed check.pr on {checked[:12]}, which holds its head's "
                f"files; to run it anyway, run `epc check --pr` in {at}"
            )
            continue
        command = commands_at(ws, repo, at).check_pr
        try:
            head = run_held(command, ws, at, Report(), check_steps, repo=repo, feature=feature)
        except (TurnRefused, StepsEnded) as error:
            raise Failure(
                f"{error}; {head[:12]} of {feature} in {repo} stays unchecked; run `epc worktree check "
                f"{shlex.quote(feature)}` again"
            ) from None
        record_checked(ws, repo, feature, head)
        print(f"epc: checked {feature} of {repo} at {head[:12]}")
    return 0


def check_steps(ws: layout.Workspace, report: Report, repo: str, feature: str) -> str:
    """The steps of a PR check; returns the head its check passed on."""
    check_feature_worktree(ws, repo, feature)
    at = layout.path(ws, repo, feature)
    head = git("rev-parse", "HEAD", cwd=at)
    try:
        return check_standing(ws, repo, at, kind="pr")
    except Disturbed as error:
        raise Failure(
            f"{error}; {head[:12]} of {feature} in {repo} stays unchecked; run `epc worktree check "
            f"{shlex.quote(feature)}` again"
        ) from None
    except CheckFailed as error:
        raise Failure(
            f"{error} on {head[:12]} of {feature} in {repo}, which stays unchecked; finish a fix task, then "
            f"run `epc worktree check {shlex.quote(feature)}` again"
        ) from None
