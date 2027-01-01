"""A feature's lifecycle: start, take, task finish, push, merge and check."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import FrameType
from types import FunctionType
from typing import Any
from typing import NamedTuple
from typing import TypeVar

from . import agent
from . import config
from . import environment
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
from .git import SECONDS
from .git import Failure
from .git import branch_config
from .git import default_base
from .git import default_branch
from .git import git
from .git import has_origin
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import one_line
from .git import plain_commit
from .git import read_git
from .git import same_files
from .git import shown
from .git import task_branch
from .git import uncommitted_lines
from .history import Graft
from .history import Unread
from .history import finished
from .history import grafts
from .history import lasting_base
from .history import listed_base
from .history import replacing
from .turn import ENDING
from .turn import MAP
from .turn import PYTHON
from .turn import CheckFailed
from .turn import TurnRefused
from .turn import commands_at
from .turn import refused
from .turn import run_check
from .turn import run_passing
from .worktree import BUILT_KEY
from .worktree import MERGE_TASK
from .worktree import NO_PEERS
from .worktree import PEERS_KEY
from .worktree import Plan
from .worktree import abort_fix
from .worktree import add_all
from .worktree import add_task
from .worktree import adding
from .worktree import base_of
from .worktree import changed_paths
from .worktree import check_branch
from .worktree import check_choice
from .worktree import check_feature_folder
from .worktree import check_folder
from .worktree import check_going_on
from .worktree import check_late
from .worktree import check_moved
from .worktree import check_peer
from .worktree import check_places
from .worktree import checked_out
from .worktree import chosen_repos
from .worktree import discard
from .worktree import discarding
from .worktree import existing
from .worktree import feature_peers
from .worktree import held_config
from .worktree import is_detached
from .worktree import is_own
from .worktree import is_peer
from .worktree import item_of
from .worktree import item_repo
from .worktree import live_record
from .worktree import load
from .worktree import merged_task
from .worktree import merged_text
from .worktree import on_branch
from .worktree import on_target
from .worktree import origin_holds
from .worktree import peer_choice
from .worktree import peer_repos
from .worktree import raw
from .worktree import remove_empty
from .worktree import remove_folders
from .worktree import some
from .worktree import take_peer
from .worktree import task_commit
from .worktree import task_fixes
from .worktree import task_issue
from .worktree import task_repo
from .worktree import task_start
from .worktree import tip_of
from .worktree import uncommitted
from .worktree import unfinished

BASE_COMMIT_KEY = "epicycleBaseCommit"
# Branch config key of a feature: the head its check.feature passed on, which epc pr ready reads.
CHECKED_KEY = "epc-checked"
# The file in git's record of a task worktree that its finish locks.
FINISHING = "epicycle-finish.lock"
# The descriptors of the FINISHING files this process has locked, which run_held passes on:
# a lock lasts as long as any process of its finish.
FINISHING_FDS: list[int] = []
# The user name GitHub takes with an app's installation token.
TOKEN_USER = "x-access-token"
# The age at which a push's token folder has lost its process.
PUSH_FOLDER_SECONDS = 3600
# The git options of a base merge and of the merge commands epc prints.
CONFLICT_STYLE = ("-c", "merge.conflictStyle=zdiff3")
# A switch of a task worktree that keeps ignored files and a submodule's own files.
SWITCH = ("switch", "-q", "--no-overwrite-ignore", "--no-recurse-submodules")
# A fast-forward of a feature worktree that keeps ignored files.
FOLLOW = ("merge", "-q", "--ff-only", "--no-overwrite-ignore")
# What the steps of run_held return.
Value = TypeVar("Value")
# `HELD <lib> <payload>`: the steps of a finish, merge or feature check, as a process of the kit.
HELD = (
    "import sys; sys.path.insert(0, sys.argv[1]); import epicycle; epicycle.set_streams(); "
    "from epicycle import feature; sys.exit(feature.held_main(sys.argv[2]))"
)
# The argv that runs HELD under MAP. No shell, which warns of a current directory that went.
HELD_ARGV = (PYTHON, "-I", "-c", MAP, PYTHON, "-I", "-B", "-c", HELD)


def check_feature_name(branch: str) -> None:
    """Refuses a name outside `<type>/<rest>`, <type> one of tracking.BRANCH_TYPES.
    check_branch refuses an empty rest."""
    kind, slash, _ = branch.partition("/")
    if kind not in tracking.BRANCH_TYPES or not slash:
        raise Failure(
            f"{branch} is not a feature name; name it <type>/<slug>, with <type> one of "
            f"{', '.join(tracking.BRANCH_TYPES)}"
        )


def deep_name(branch: str) -> str | None:
    """The refusal of a branch of more than one `/`, for the caller to raise
    where origin has no branch of that name."""
    if branch.count("/") <= 1:
        return None
    return f"{branch} has more than one `/`; name it <type>/<slug>"


def check_startable(branch: str, hosted: bool) -> None:
    """Refuses a name `epc feature start` reads as an issue, one that takes no folder,
    and where hosted, in a repo whose origin a provider serves, one check_feature_name refuses."""
    if item_of(branch):
        raise Failure(f"its branch {branch} reads as an issue")
    layout.folder(layout.Workspace(Path(), {}), branch)
    if hosted:
        check_feature_name(branch)


def feature_plan(
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str | None,
    based: tracking.Based,
    take: bool = False,
) -> Plan:
    """Fetches origin.
    A local branch resumes where its config holds a start commit, as start writes it.
    Another is adopted where its feature worktree holds it, unless it is origin's default branch;
    with take, also where origin's branch holds its commits.
    Its config then takes its start commit, and origin's default branch where it has no base.
    Else start refuses it (taken_locally), but in a worktree or the primary checkout,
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
        placed = (
            unstarted
            and on_target(primary, branch, target)
            and not default_taken(primary, repo, branch)
        )
        adopted = placed or unstarted and take and origin_holds(primary, branch)
        if unstarted and not adopted and checked_out(primary, branch) is None:
            raise Failure(taken_locally(ws, repo, branch, based))
        if placed:
            plan = Plan(repo, primary, target, branch)
            plan.held = True
        else:
            plan = existing(ws, repo, branch, target)
        if base is None and issue_base is not None:
            plan.config[BASE_KEY] = issue_base
        elif base is not None:
            found, held = base_of(primary, repo, base)[0], branch_config(primary, branch, BASE_KEY)
            if held is not None and held != found:
                raise Failure(f"{branch} of {repo} already has the base {held}")
            plan.config[BASE_KEY] = found
        if adopted:
            held = plan.config.get(BASE_KEY) or branch_config(primary, branch, BASE_KEY)
            found = base_of(primary, repo, held) if held else default_base(primary, repo)
            start = workspace.start_commit(primary, local, found[1])
            plan.config.update({BASE_KEY: found[0], START_KEY: start})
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
            again = tracking.add_command(
                ws, repo, branch, True, tracking.BRANCH, titled=based.opening(repo)
            )
            raise Failure(
                f"origin/{branch} shares no commit with its base {found[0]}; run `{again}`, "
                "naming the base it started from"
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
    if refusal := deep_name(branch):
        raise Failure(refusal)
    listed = listed_base(ws, repo, *found, fetch=True)
    start = git("rev-parse", listed[1], cwd=primary)
    return Plan(
        repo,
        primary,
        target,
        branch,
        start=start,
        config={BASE_KEY: found[0], START_KEY: start},
        source=listed[0] if listed != found else None,
    )


def default_taken(primary: Path, repo: str, branch: str) -> str | None:
    """The refusal of origin's default branch, which is never named for a take or a removal."""
    if branch != default_branch("origin", cwd=primary):
        return None
    return f"{branch} is the default branch of {repo}; name another branch"


def taken_locally(ws: layout.Workspace, repo: str, branch: str, based: tracking.Based) -> str:
    """The refusal of a local branch epc did not start, checked out nowhere."""
    primary = layout.path(ws, repo)
    if refusal := default_taken(primary, repo, branch):
        return refusal
    held = f"{branch} of {repo} is a local branch epc did not start"
    if origin_holds(primary, branch):
        return (
            f"{held}, with all its commits on origin; name another branch, or if the user asks, run "
            f"{based.taking(repo)}"
        )
    own = git(
        *("rev-list", "--count", f"refs/heads/{branch}"),
        *("--not", f"--exclude={branch}", "--branches", "--remotes"),
        cwd=primary,
    )
    delete = f"git -C {shlex.quote(str(primary))} branch -D {shlex.quote(branch)}"
    return (
        f"{held}, with {own} of its commits on no other branch or remote; name another branch, or if "
        f"the user asks, run `{delete}`, then `{based.rerun}`"
    )


def taken_on_origin(ws: layout.Workspace, repo: str, branch: str, based: tracking.Based) -> str:
    """The refusal of a branch origin holds, its ways on by its PRs and feature issue.
    An origin without a provider and PRs the host leaves unread leave their state out."""
    primary = layout.path(ws, repo)
    if refusal := default_taken(primary, repo, branch):
        return refusal
    take = f"run {based.taking(repo)}"
    plain = f"{branch} exists on origin; name another branch, or if the user asks, {take}"
    host, own = tracking.served(ws, repo)
    if host is None:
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
    return f"{branch} exists on origin, {state}; name another branch, or if the user asks, {ways}"


def branch_pulls(ws: layout.Workspace, repo: str, branch: str) -> list[provider.Details]:
    """tracking.branch_pulls of ws's repo. Raises provider.HostError."""
    host, own = tracking.served(ws, repo)
    assert host is not None
    return tracking.branch_pulls(provider.session_of(host, ws.root), own, branch)


def forward_of(ws: layout.Workspace, repo: str, branch: str) -> tuple[Path | None, str] | None:
    """(worktree holding repo's local branch or None, origin's ref) where origin's branch is ahead
    of the local one (behind_origin); None where it is not."""
    primary = layout.path(ws, repo)
    held = checked_out(primary, branch)
    held = Path(held) if held is not None else None
    remote = behind_origin(ws, repo, primary, branch, held)
    return (held, remote) if remote is not None else None


def start(
    branch: str,
    repos: Sequence[str] = (),
    base: str | None = None,
    peers: str | None = None,
    cwd: str | Path | None = None,
    take: bool = False,
    title: str | None = None,
    epic: str | None = None,
    section: str | None = None,
) -> int:
    """branch may be an item, as provider.parse_name reads it:
    an open feature issue of the repo item_repo gives, its title naming the branch.
    title: opens the feature issue of a branch without one, right before the claim,
    and completes one an earlier run opened (plan.open_features);
    epic places the issue, and section is the file of its task's section.
    Without title a branch without an issue is refused, on an origin with a provider.
    A repo whose feature worktree is already on branch, with a start commit
    and the base base names, takes no worktree;
    with take, or where the workspace owns the feature, it fast-forwards to origin's branch.
    peers: the --peers value, limiting the feature folder's peers.
    take: takes over a feature origin holds (feature_plan, forward_of);
    refuses one no chosen repo's origin holds, unless an orchestrator owns it.
    Where agents have an identity, the claim (tracking.Based.claim) is the last refusal:
    a plain start refuses a feature another orchestrator owns.
    Every other refusal comes before any issue is posted and any worktree added.
    A claim whose worktree then fails stays, and the same command finishes it.
    A failing setup keeps its worktree and exits 1."""
    cwd = Path(cwd or Path.cwd())
    ws = load(cwd)
    titled = None
    if title is not None:
        title = items.one_line(title, "--title", "the feature's title")
        titled = tracking.Titled(title, epic, section)
    elif epic is not None or section is not None:
        raise Failure("--epic and --file describe the issue --title opens; add --title <title>")
    item, typed, found = item_of(branch), branch, None
    if item is not None:
        chosen = [item_repo(ws, branch, item, list(repos), cwd)]
    else:
        chosen = chosen_repos(ws, list(repos), cwd)
    rerun = tracking.add_command(ws, ",".join(chosen), typed, take, base, peers, titled)
    if item is not None:
        if titled is not None:
            raise Failure(f"{typed} names an issue, which already has a title; drop --title")

        def fix(named: str) -> str:
            return tracking.add_command(ws, chosen[0], named, take, base, peers)

        held = tracking.feature_issue(
            ws, chosen[0], item[2], bare=item[1] is None and not repos, rerun=rerun, naming=fix
        )
        check_going_on(ws, chosen[0], held, "a feature worktree", rerun)
        found, branch = held[:2], held[2]
    check_branch(branch, layout.path(ws, chosen[0]))
    check_folder(ws, branch)
    placed = [
        repo
        for repo in chosen
        if not unfinished(layout.path(ws, repo), layout.path(ws, repo, branch))
        and on_branch(ws, repo, branch)
        and branch_config(layout.path(ws, repo), branch, START_KEY) is not None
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
    for repo in chosen if take or agent.has_identity(ws.root) else fresh:
        git("fetch", "-q", "--prune", "origin", cwd=layout.path(ws, repo))
    based = tracking.Based(ws, chosen, branch, rerun, take, found, titled)
    check_owners(ws, chosen, branch, based, take)

    def claim(plans: Sequence[Plan] = ()) -> None:
        if based.lacking:
            check_feature_name(branch)
        if based.work:
            steps = [tracking.work_fix(issue, branch) for issue in based.work.values()]
            for repo in chosen:
                if opens := based.opening(repo):
                    # A title goes with a repo that lacks its issue alone.
                    away = take and has_ref(layout.path(ws, repo), f"refs/remotes/origin/{branch}")
                    steps.append(tracking.add_command(ws, repo, branch, away, base, peers, opens))
            steps.append(tracking.add_command(ws, ",".join(chosen), typed, take, base, peers))
            named = "`, then `".join(steps)
            raise Failure(f"{branch} has no open feature issue; run `{named}`")
        if titled is not None:
            from . import plan  # plan imports this module

            fresh_bases = {held.repo: held.config.get(BASE_KEY) for held in plans}
            bases = {
                repo: fresh_bases.get(repo)
                or branch_config(primary, branch, BASE_KEY)
                or default_base(primary, repo)[0]
                for repo, primary in ((repo, layout.path(ws, repo)) for repo in chosen)
            }
            plan.open_features(ws, based, titled, bases)
        elif based.lacking:
            again = tracking.add_command(
                ws, ",".join(based.lacking), branch, take, base, peers, tracking.UNTITLED
            )
            raise Failure(f"{branch} has no open feature issue; run `{again}`")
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
    claim(plans)
    for repo, held, remote in forwards:
        move_to(layout.path(ws, repo), branch, held, remote)
    for repo in placed:
        if repo not in (found[0] for found in forwards):
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
    failed = add_all(ws, plans + peer_plans)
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
    titled = next(filter(None, map(based.opening, chosen)), None)
    plain = tracking.add_command(ws, ",".join(chosen), branch, titled=titled)
    raise Failure(f"{branch} is not on origin in {', '.join(chosen)}; run `{plain}`")


# What a user's config changes in the diff of git diff-tree, set to git's defaults.
DIFF_CONFIG = (
    *("-c", "core.quotePath=true"),
    *("-c", "core.attributesFile=/dev/null"),
    *("-c", "diff.suppressBlankEmpty=false"),
)
DIFF_OPTIONS = ("-p", "--binary", "--indent-heuristic", "--diff-algorithm=default")


def change_id(primary: Path, old: str, new: str, around: int = 3) -> str:
    """The patch id of the change from old to new, whitespace and the lines around it included;
    the same in each clone, and on another base that holds those lines. Empty for no change.
    around: how many lines on each side count; with 0, the place of a change does not."""
    # The options below decide alone, in each environment.
    env = environment.copy(without=(*config.HOOK_GIT_VARIABLES, "GIT_DIFF_OPTS"))

    def read(*args: str, given: bytes = b"") -> bytes:
        run = subprocess.run(["git", *args], cwd=primary, input=given, capture_output=True, env=env)
        if run.returncode != 0:
            raise Failure(f"git {' '.join(args)}: {one_line(run.stderr.decode(errors='replace'))}")
        return run.stdout

    # The .gitattributes files of the empty tree: none, whatever files the primary holds.
    empty = read("hash-object", "-t", "tree", "--stdin").decode().strip()
    options = (f"--attr-source={empty}", *DIFF_CONFIG, "diff-tree", f"-U{around}", *DIFF_OPTIONS)
    diff = read(*options, old, new)
    return read("patch-id", "--verbatim", given=diff).split(b" ", 1)[0].decode()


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
            f"{checkout} has commits that are not on {branch}; {bring(checkout, branch, named)}"
        )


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
        past = past_commits(primary, checkout, feature, branch, commit)
        # A finish ended during its commit leaves that commit past commit.
        theirs = [c for c in past if not is_own(checkout, feature, branch, c)]
        if head != commit:
            shown("update-ref", "--no-deref", "HEAD", commit, head, cwd=checkout, echo=True)
        paths = uncommitted_paths(checkout)
        shown(*SWITCH, branch, cwd=checkout, echo=True)
    except Failure as error:
        refusal = str(error)
    said = []
    if paths or theirs:
        among = f", from the commit {', '.join(c[:12] for c in theirs)} too" if theirs else ""
        said.append(
            f"what changed meanwhile is uncommitted in {checkout}: {some(paths) or 'no file'}{among}"
        )
    # A failing post-checkout hook fails a switch git made.
    if refusal is not None and is_detached(checkout):
        said.append(
            f"{refusal}; {checkout} is not back on {branch}: commit or move the changes there, then "
            + bring(checkout, branch, "<commit>")
        )
    return "; ".join(said)


def staged_commit(checkout: Path, built: str) -> str:
    """The commit for put_back where git commit on built's parent ended early:
    a commit hook may have staged files, which built lacks.
    The commit that git made, else a new one of the index;
    built where HEAD has another commit past it, a hook's own."""
    now, parent = git("rev-parse", "HEAD", f"{built}^", cwd=checkout).split()
    if now == parent:
        return plain_commit(checkout, git("write-tree", cwd=checkout), parent)
    return now if read_git("rev-parse", f"{now}^", cwd=checkout) == parent else built


def take_back(primary: Path, checkout: Path, feature: str, branch: str, rerun: str) -> None:
    """Puts a task worktree that a killed finish left off branch back on it.
    A finish killed in its check left its commit's files staged on the feature's head."""
    if not is_detached(checkout):
        if git("branch", "--show-current", cwd=checkout) != branch:
            shown(*SWITCH, branch, cwd=checkout, echo=True)
        return
    head = git("rev-parse", "HEAD", cwd=checkout)
    held = git("write-tree", cwd=checkout)
    made = (branch_config(checkout, branch, BUILT_KEY) or "").partition(" ")[0]
    # A commit hook may have staged files, which the merge of the task lacks.
    if made and read_git("rev-parse", f"{made}^", f"{made}^{{tree}}", cwd=checkout) == (
        f"{head}\n{held}"
    ):
        built = made
    else:
        _, _, tree, conflicts = merged_task(checkout, feature, branch, head)
        built = plain_commit(checkout, tree, head) if not conflicts and held == tree else head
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
            {
                "cwd": os.getcwd(),
                "report": str(path),
                "steps": steps.__name__,
                "args": args,
                "seconds": SECONDS,
            }
        )
        lib = str(Path(__file__).resolve().parent.parent)
        env = environment.copy(without=config.HOOK_GIT_VARIABLES)
        turn = command is not None
        try:
            status, line, seen = run_passing(
                [*HELD_ARGV, lib, payload], checkout, env, turn, FINISHING_FDS
            )
        finally:
            report.read(path)
    if turn and status == lock.REFUSED:
        raise refused("the check turn", line, seen)
    if "error" in report.values:
        raise Failure(report.values["error"])
    if status != 0:
        raise StepsEnded(f"the process running its steps ended with exit status {status}")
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
    # An epc from before the key may have written the payload.
    SECONDS.update(data.get("seconds", {}))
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
    except OSError as error:
        report.note(error=layout.os_reason(error))
        return 1
    return 0


class Disturbed(Failure):
    """Files of a worktree that changed beside the command using them.
    The message holds the paths and the fix."""


class CommitRefused(Failure):
    """git made no commit of a task: a hook refused it, or git itself."""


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


def uncommitted_paths(checkout: Path) -> list[str]:
    held = standing(checkout)
    return list(dict.fromkeys([*held.loose, *changed_paths(checkout, held.head, held.tree)]))


def check_standing(ws: layout.Workspace, repo: str, checkout: Path, kind: str = "task") -> str:
    """run_check for the files checkout holds; returns their HEAD.
    For "feature", checkout.setup runs first where the repo names the check,
    its writes judged as the check's are.
    A pass counts for files that stood still: raises Disturbed where HEAD or the index
    changed meanwhile, or where a file differs from the index."""
    before = standing(checkout)
    # The worktree's install dates from its creation, or from the last feature check.
    if kind == "feature" and commands_at(ws, repo, checkout).check_feature:
        workspace.setup(ws, repo, checkout)
    run_check(ws, repo, checkout, kind)
    after = standing(checkout)
    if after == before and not after.loose:
        return before.head
    paths = [*after.loose, *changed_paths(checkout, before.tree, after.tree)]
    if after.head != before.head:
        paths.insert(0, f"HEAD, now {after.head[:12]}")
    raise Disturbed(
        f"{some(dict.fromkeys(paths))} changed during the check; "
        "commit, or have git ignore, what the setup or the check wrote; commit in the task what someone changed"
    )


def judged_merge(
    primary: Path,
    checkout: Path,
    feature: str,
    branch: str,
    head: str,
    way: str = "",
    ref: str | None = None,
) -> tuple[str, str, str]:
    """(where branch forked from feature, its tip, the tree of its change on head).
    Refuses a conflict, and a change that differs from the task's own, each ending in way.
    ref: as for task_start."""
    start, tip, tree, conflicts = merged_task(checkout, feature, branch, head, ref)
    then = f"; {way}" if way else ""
    if conflicts:
        raise Failure(f"{branch} conflicts with {feature} in {some(conflicts)}{then}")
    # The feature may have changed the lines around the task's.
    if change_id(primary, head, tree, around=0) != change_id(primary, start, tip, around=0):
        raise Failure(
            f"the change {branch} makes on {feature} differs from the task's own, "
            f"{start[:12]}..{branch}{then}"
        )
    return start, tip, tree


def merge_way(feature: str, source: str, head: str, branch: str, checkout: Path, rerun: str) -> str:
    """The next step of a finish refused for its task's merge or check.
    source: the branch of feature to merge; head: the commit feature stays at."""
    return (
        f"{feature} stays at {head[:12]}: merge {source} into {branch} in {checkout}, "
        f"fix the failure there, then run `{rerun}` again"
    )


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
) -> str:
    """Commits the net change of branch onto head, the feature's, in the task worktree at checkout.
    The merged files become a commit before the worktree changes, noted in report as built,
    with the start and the tip of the change it holds:
    git then refuses a switch to it that would overwrite a file.
    git commit comes ahead of the check, so that a hook's refusal does not cost its run.
    The check then finds the commit's files staged on head.
    Refuses a conflict, a result whose change differs from the task's,
    a refusing commit hook and a failing check;
    raises Disturbed for files that changed meanwhile or that block the switch.
    paragraphs: the commit message's paragraphs.
    writer: the Writer that names the author.
    Returns the commit, noted in report and the branch's config ahead of the check."""
    start, tip, tree = judged_merge(primary, checkout, feature, branch, head)
    built = plain_commit(checkout, tree, head)
    report.note(built=built, start=start, tip=tip)
    try:
        shown(*SWITCH, "--detach", built, cwd=checkout, echo=True)
    except Failure as error:
        # git ends so where it lists files in its way; a merge under way it names with its fix.
        listed = str(error).endswith("; Aborting")
        fix = f"; commit or move those files in {checkout}" if listed else ""
        raise Disturbed(f"{error}{fix}") from None
    held = uncommitted_paths(checkout)
    if held:
        raise Disturbed(
            f"{checkout} has uncommitted changes: {some(held)}; commit or move them, "
            f"or merge {feature} into {branch} there"
        )
    shown("reset", "-q", "--soft", head, cwd=checkout, echo=True)
    report.note(committing=True)
    try:
        shown(
            "commit",
            "-q",
            *(arg for text in paragraphs for arg in ("-m", text)),
            cwd=checkout,
            echo=True,
            env=writer.author_env(),
        )
    except Failure as error:
        raise CommitRefused(str(error)) from None
    commit, *parents = git("rev-list", "--parents", "-n", "1", "HEAD", cwd=checkout).split()
    if parents != [head]:
        raise Disturbed(f"HEAD of {checkout} moved to {commit[:12]}")
    report.note(commit=commit)
    git("config", f"branch.{branch}.{BUILT_KEY}", f"{commit} {tip}", cwd=primary)
    # put_back names the files.
    if uncommitted_paths(checkout):
        raise Disturbed(
            "a commit hook or an edit left files uncommitted; commit or discard them, "
            "and have the hook write only files that git ignores"
        )
    shown("reset", "-q", "--soft", head, cwd=checkout, echo=True)
    check_standing(ws, repo, checkout)
    shown("reset", "-q", "--soft", commit, cwd=checkout, echo=True)
    return commit


def check_stayed(primary: Path, checkout: Path, branch: str, refusal: str) -> None:
    """Refuses a task whose branch or worktree went while its command waited."""
    if not has_ref(primary, f"refs/heads/{branch}") or not (checkout / ".git").exists():
        raise Failure(refusal)


def went(checkout: Path, rerun: str) -> str:
    return f"the task of {checkout} finished or was removed during the wait; run `{rerun}` again"


def check_worktrees(ws: layout.Workspace, repo: str, feature: str, checkout: Path) -> None:
    check_feature_worktree(ws, repo, feature)
    if uncommitted_lines(checkout):
        raise uncommitted(checkout, "task")


def check_feature_worktree(ws: layout.Workspace, repo: str, feature: str) -> None:
    check_feature_folder(ws, repo, feature, shlex.join([feature, "--repo", repo]))
    feature_at = layout.path(ws, repo, feature)
    if uncommitted_lines(feature_at):
        raise uncommitted(feature_at, "feature")


@contextlib.contextmanager
def push_folder() -> Generator[Path]:
    """A private folder for a push's token, gone once the context ends.
    A signal that ends epc removes it first, then does what it did before the context;
    one that a killed epc left goes at a push after PUSH_FOLDER_SECONDS."""
    temporary = Path(tempfile.gettempdir())
    for left in temporary.glob("epicycle-push.*"):
        with contextlib.suppress(OSError):
            if time.time() - left.lstat().st_mtime > PUSH_FOLDER_SECONDS:
                shutil.rmtree(left)
    # Named ahead of its making, so that the handler knows it at any moment.
    folder = temporary / f"epicycle-push.{secrets.token_hex(8)}"
    saved = {signum: signal.getsignal(signum) for signum in ENDING}

    def end(signum: int, frame: FrameType | None) -> None:
        shutil.rmtree(folder, ignore_errors=True)
        signal.signal(signum, saved[signum])
        signal.raise_signal(signum)

    try:
        for signum, previous in saved.items():
            if previous is not signal.SIG_IGN:
                signal.signal(signum, end)
        folder.mkdir(mode=0o700)
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        for signum, previous in saved.items():
            signal.signal(signum, previous)


class Writer:
    """How a task commit is written and pushed.
    All None: the user authors the commits and the push goes to origin as configured.

    author   [name, email] of the agents' login, the commits' author; the name is the login
    url      the HTTPS URL on GitHub the push goes to with token; None for none
    token    function that reads the token of the agents' login for the repo, called at each push
    waiting  why the push and host steps wait: no agents' identity, in an agent session
    at_work  the check of the feature's PRs (check_at_work), called directly ahead of the push;
             set by the steps that push
    """

    def __init__(
        self,
        author: list[str] | None = None,
        url: str | None = None,
        token: Callable[[], environment.Secret] | None = None,
        waiting: str | None = None,
    ) -> None:
        self.author, self.url, self.token, self.waiting = author, url, token, waiting
        self.at_work: Callable[[], object] | None = None

    def waits(self, held: str, rerun: str, again: str = "") -> str:
        """The line that held waits, with the run of rerun that ends the wait."""
        return f"{held}: {self.waiting}; then run `{rerun}`{again}"

    def author_env(self) -> dict[str, str]:
        return (
            {"GIT_AUTHOR_NAME": self.author[0], "GIT_AUTHOR_EMAIL": self.author[1]}
            if self.author
            else {}
        )

    @contextlib.contextmanager
    def push_env(self, cwd: str | Path) -> Generator[dict[str, str]]:
        """The variables of git's environment for one push, whose token is in a file
        that lasts as long as the context.
        Adds, through GIT_CONFIG_COUNT past the entries the project environment holds:
        the URL mapped to itself, whose full length beats a user's rule rewriting a prefix of it;
        the token's file, through the only credential helper left for the URL's host;
        the token's user name, over one the user's config sets;
        no path in git's question, which the token's file would not answer,
        over a user who sets useHttpPath to true;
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
        host = f"{url.scheme}://{url.netloc}"
        try:
            token = self.token()
        except (config.ConfigError, layout.LayoutError) as error:
            raise Unpushed(
                f"cannot read the token of the agents' login for the push: {error}"
            ) from None
        with push_folder() as folder:
            path = folder / "credentials"
            password = urllib.parse.quote(token.reveal(), safe="")
            agent.write_private(path, f"{url.scheme}://{TOKEN_USER}:{password}@{url.netloc}\n")
            entries += [
                (f"credential.{host}.helper", ""),
                (f"credential.{host}.helper", f"store --file {shlex.quote(str(path))}"),
                (f"credential.{host}.username", TOKEN_USER),
                (f"credential.{host}.useHttpPath", "false"),
                (f"http.{self.url}.extraHeader", ""),
            ]
            yield dict(config_env(entries, count), GIT_TERMINAL_PROMPT="0")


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
    Where agents have an identity: its login, pushing to the entry's HTTPS URL
    whatever form origin takes. Without one: the user, waiting in an agent session.
    Off GitHub: the user, pushing as configured.
    Refuses where the agents' login goes unread or gives no token;
    rerun names the command to run again."""
    host, served = tracking.served(ws, repo)
    if host is not provider.PROVIDERS[0]:
        return Writer()
    try:
        token = agent.token(served, ws.root)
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
            f"cannot read the agents' login, the commit's author: {error}; run `{rerun}` again"
        ) from None
    return Writer(author, host.git_url(served), functools.partial(agent.token, served, ws.root))


# The fix for a private term in a commit made before the step that refuses it.
HELD_FIX = "ask the user to rewrite that commit without the term"


class Moved(Failure):
    """A feature branch that moved during a task commit's build, locally or on origin.
    ref: the branch as named; detail: git's refusal or None."""

    def __init__(self, ref: str, detail: str | None = None) -> None:
        super().__init__(f"{ref} moved" + (f": {detail}" if detail else ""))
        self.ref, self.detail = ref, detail


def push_commit(
    ws: layout.Workspace, repo: str, feature: str, commit: str, writer: Writer, rerun: str
) -> Failure | None:
    """Pushes as writer does: to writer's URL with its token, else to origin.
    Origin's tracking ref and feature's upstream follow.
    Refuses, as Unpushed, where a commit the push would send holds a private term.
    Raises for what check_owner and writer.at_work refuse.
    Returns the push's Failure, origin fetched; None where origin holds commit."""
    primary, cwd = layout.path(ws, repo), layout.path(ws, repo, feature)
    cwd = cwd if cwd.is_dir() else primary
    found = privacy.refusals(primary, [commit], HELD_FIX, workspace=ws.root)
    if found:
        return Unpushed("\n".join(found))
    assert writer.at_work is not None
    check_owner(ws, repo, feature, writer, rerun)
    writer.at_work()
    ref = f"{commit}:refs/heads/{feature}"
    try:
        with writer.push_env(cwd) if writer.url is not None else contextlib.nullcontext() as env:
            shown("push", "-q", writer.url or "origin", ref, cwd=cwd, echo=True, env=env)
        if writer.url is not None:
            shown("update-ref", f"refs/remotes/origin/{feature}", commit, cwd=cwd, echo=True)
    except Unpushed as error:
        return error
    except Failure as error:
        # The push may have passed and its answer not come.
        with contextlib.suppress(Failure):
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        if not pushed(primary, feature, commit):
            return error
    git("config", f"branch.{feature}.remote", "origin", cwd=primary)
    git("config", f"branch.{feature}.merge", f"refs/heads/{feature}", cwd=primary)
    return None


def push(
    ws: layout.Workspace, repo: str, feature: str, fix: str, writer: Writer, rerun: str
) -> list[str]:
    """Returns the failures, each ending in fix."""
    primary = layout.path(ws, repo)
    if not has_origin(primary):
        return []
    head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    error = push_commit(ws, repo, feature, head, writer, rerun)
    return [f"{one_line(str(error))}; {fix}"] if error else []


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
        f"{feature} and origin/{feature} diverged: {feature} has {', '.join(c[:12] for c in lacked)}, which "
        f"origin/{feature} does not have; ask the user to run `{keep}` to keep them, then `{reset}` to move "
        f"{feature} back; their changes come back through a task"
    )


def fetch_origin(primary: Path, feature: str, rerun: str) -> None:
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure as error:
        raise Failure(f"{error}; {feature} stays as it is: run `{rerun}` again") from None


def follow_origin(
    ws: layout.Workspace,
    repo: str,
    primary: Path,
    feature: str,
    feature_at: Path | None,
    rerun: str,
) -> None:
    """Fetches origin and fast-forwards feature in its feature worktree at feature_at
    where origin's feature is ahead;
    refuses a feature diverged from origin's.
    A branch origin lacks stays.
    rerun: the command to run again."""
    fetch_origin(primary, feature, rerun)
    remote = behind_origin(ws, repo, primary, feature, feature_at)
    if remote is not None:
        move_to(primary, feature, feature_at, remote)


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
    held = f"{error}; origin/{feature} has the commit {commit[:12]}"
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
        f"{held}, but {feature} is still behind origin/{feature}: ask the user to clear what blocks the "
        f"fast-forward in {feature_at}, then run `{rerun}`"
    )


def check_owner(ws: layout.Workspace, repo: str, feature: str, writer: Writer, rerun: str) -> None:
    """Refuses, where agents have an identity,
    a feature whose issue's Owner line names another orchestrator than this workspace's,
    and one whose Owner line goes unread."""
    if not writer.author:
        return
    try:
        refusal = tracking.owned_branch(ws, repo, feature)
    except (items.Failure, tracking.Doubled):  # a damaged workspace ID, or two issues
        raise
    except (config.ConfigError, layout.LayoutError, provider.HostError, Failure) as error:
        what = f"cannot read the Owner line of {feature}: {error}"
        raise Failure(tracking.then_rerun(what, rerun)) from None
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


@contextlib.contextmanager
def finishing(
    ws: layout.Workspace, repo: str, feature: str, task: str, rerun: str, wait: bool = False
) -> Generator[None]:
    """Keeps task's worktree to one finish or cancel until the block ends;
    a killed one's lock ends with the process of its steps.
    Where another holds it, waits with wait, else refuses; a worktree that is gone needs none."""
    checkout = layout.path(ws, repo, feature, task)
    admin = live_record(checkout)
    work = (
        f"another command on the merge into {feature}"
        if task == MERGE_TASK
        else f"a finish or cancel of {task}"
    )
    if admin is None:
        yield
        return
    with open(admin / FINISHING, "a") as handle:
        try:
            free = lock.try_lock(handle.fileno(), admin / FINISHING)
            if wait and not free:
                print(f"epc: waiting for {work} to end", file=sys.stderr, flush=True)
                lock.wait_lock(handle.fileno(), admin / FINISHING)
                free = True
        except lock.Refusal:
            raise Failure(
                f"cannot lock a file in {admin}; move the workspace to a local folder"
            ) from None
        if not free:
            raise Failure(f"{work} is running in {checkout}; once it ends, run `{rerun}` again")
        FINISHING_FDS.append(handle.fileno())
        try:
            yield
        finally:
            FINISHING_FDS.remove(handle.fileno())


@contextlib.contextmanager
def finishing_merge(
    ws: layout.Workspace, feature: str, rerun: str, wait: bool = False
) -> Generator[None]:
    """finishing of the merge into feature, in each worktree of its folder:
    the peers outlast the merge's own worktree while the folder is removed.
    Refuses, also with wait, while another process adds one of them."""
    for repo in ws.repos:
        busy = adding(layout.path(ws, repo, feature, MERGE_TASK))
        if busy is not None:
            raise Failure(f"{busy}; once it ends, run `{rerun}` again")
    with contextlib.ExitStack() as held:
        for repo in ws.repos:
            held.enter_context(finishing(ws, repo, feature, MERGE_TASK, rerun, wait))
        yield


def merge_running(ws: layout.Workspace, feature: str) -> bool:
    """Whether a live process makes, finishes or drops the merge into feature.
    Creates no file."""
    for repo in ws.repos:
        checkout = layout.path(ws, repo, feature, MERGE_TASK)
        if adding(checkout) is not None:
            return True
        admin = live_record(checkout)
        if admin is None:
            continue
        # A file system without locks has no merge that holds one.
        with contextlib.suppress(FileNotFoundError, lock.Refusal), open(admin / FINISHING) as file:
            if not lock.try_lock(file.fileno(), admin / FINISHING):
                return True
    return False


def merge_started(ws: layout.Workspace, feature: str) -> bool:
    """Whether the merge into feature got past the setup of its worktree:
    its branch then records the base."""
    branch = task_branch(feature, MERGE_TASK)
    return any(
        branch_config(layout.path(ws, repo), branch, BASE_KEY) for repo in merge_repos(ws, feature)
    )


def squash_task(
    ws: layout.Workspace,
    task: layout.Task,
    message: str,
    feature: str,
    noted: bool = False,
) -> int:
    """Commits task on its feature branch as one commit with the trailer Task: #<n>.<k>.
    Where the task's checkout names a check, one check turn spans finish_steps.
    Ahead of that turn, refuses a task that conflicts with the feature
    or whose change the merge alters (judged_merge).
    Refuses a feature another orchestrator owns (check_owner),
    and a task whose review stands against it (review.check_finish).
    Refuses each read of these that fails, but for a waiting writer.
    Opens the feature's PR where it has none.
    A repo without origin, or a waiting writer, commits locally.
    A failure puts the task worktree back on its branch (put_back)
    and leaves the feature branch unchanged,
    unless origin holds the task commit:
    then the task worktree stays at it for the finish that removes it.
    Prints each git command that changes a ref, the index or a worktree.
    noted: the caller has printed that the task's feature issue goes unread."""
    repo = task_repo(ws, feature, task)
    primary = layout.path(ws, repo)
    checkout = layout.path(ws, repo, feature, task)
    branch = task_branch(feature, task)
    rerun = tracking.finish_command(task, feature, tracking.MESSAGE)
    if not message.strip():
        raise Failure(f"the commit message is empty; run `{rerun}`")
    paragraphs = [message, f"Task: {task.name}"]
    if not has_ref(primary, f"refs/heads/{branch}"):
        raise Failure(f"{repo} has no branch {branch}")
    check_held(primary, checkout, feature, branch)
    if is_detached(checkout):
        # finish_steps takes it back, once in the check turn.
        check_feature_worktree(ws, repo, feature)
    else:
        check_worktrees(ws, repo, feature, checkout)
    author = writer_of(ws, repo, rerun)
    # A finish that sends nothing goes on past a failed read.
    going = f"the finish of {task} on {feature} goes on" if author.waiting else None
    pulls = open_pulls(ws, repo, feature, rerun, going)
    check_draft(pulls, rerun)
    # review imports this module.
    from . import review

    remote = has_origin(primary) and not author.waiting
    # The head follow_origin gives the feature in finish_steps, which moves no branch here.
    source = f"refs/heads/{feature}"
    if remote:
        fetch_origin(primary, feature, rerun)
        feature_at = layout.path(ws, repo, feature)
        source = behind_origin(ws, repo, primary, feature, feature_at) or source
    start = task_start(primary, feature, branch, source)
    if not git("diff", "--stat", start, f"refs/heads/{branch}", cwd=primary):
        raise Failure(f"{branch} has no changes to commit onto {feature}")
    reviewed, judged = review.check_finish(ws, task, feature, source, rerun, going, noted)
    head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    # build judges the merge again: the feature can move during the wait.
    named = source.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    way = merge_way(feature, named, head, branch, checkout, rerun)
    onto = git("rev-parse", source, cwd=primary)
    # A merge in a worktree that a killed finish left detached would not reach the task:
    # finish_steps takes it back first.
    if not is_detached(checkout):
        judged_merge(primary, checkout, feature, branch, onto, way, source)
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
            judged=judged,
            noted=noted,
        )
    except BaseException as error:
        built, held = report.values.get("built"), report.values.get("commit")
        left = ""
        if built and not (held and pushed(primary, feature, held)):
            if not held and report.values.get("committing"):
                built = staged_commit(checkout, built)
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
    if reviewed and not author.waiting:
        start, tip, built = (report.values[name] for name in ("start", "tip", "built"))
        review.keep_change((reviewed, judged), primary, start, tip, built)
    return after_squash(
        ws,
        repo,
        feature,
        task,
        commit,
        tracking.summary(message),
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
    judged: str,
    noted: bool,
) -> str:
    """Builds the task commit on the feature's head, checks it,
    pushes it and fast-forwards the feature worktree; returns the commit.
    A feature that moves during the build, locally or on origin,
    takes one rebuild onto its new head.
    Refuses, ahead of each build and again once its check passed, what review.check_finish refuses;
    ahead of a build, also a task whose change is not judged, its patch id as the finish began.
    Refuses a task blocked or cancelled during its check.
    opened: the numbers of the feature's PRs open as the finish began.
    noted: as for squash_task.
    A failure leaves the task worktree as it is, for the caller to put back:
    report holds built from the switch to that commit on,
    committing from the start of git commit on, and commit once git made it."""
    # A check turn runs these steps in another process, which gets task as plain JSON text.
    task = layout.Task(task)
    primary = layout.path(ws, repo)
    checkout, feature_at = layout.path(ws, repo, feature, task), layout.path(ws, repo, feature)
    branch = task_branch(feature, task)
    check_stayed(primary, checkout, branch, went(checkout, rerun))
    # The finish ahead removes the task folder after its turn.
    if task_commit(ws, repo, feature, task):
        raise Failure(went(checkout, rerun))
    check_held(primary, checkout, feature, branch)
    take_back(primary, checkout, feature, branch, rerun)
    check_worktrees(ws, repo, feature, checkout)
    author = writer_of(ws, repo, rerun)
    remote = has_origin(primary) and not author.waiting
    going = f"the finish of {task} on {feature} goes on" if author.waiting else None
    author.at_work = functools.partial(check_at_work, ws, repo, feature, task, opened, rerun, going)
    # review imports this module.
    from . import review

    for rebuild in (False, True):
        if remote:
            follow_origin(ws, repo, primary, feature, feature_at, rerun)
        author.at_work()
        head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
        ref = f"refs/heads/{feature}"
        if review.check_finish(ws, task, feature, ref, rerun, going, noted)[1] != judged:
            raise Failure(
                f"the change of {task} is not the one this finish began with; run `{rerun}` again"
            )
        try:
            commit = build(
                ws,
                report,
                repo,
                primary,
                checkout,
                feature,
                head,
                branch,
                paragraphs,
                author,
            )
        except (TurnRefused, Disturbed) as error:
            raise Failure(f"{error}; {feature} stays at {head[:12]}; run `{rerun}` again") from None
        except CommitRefused as error:
            raise Failure(
                f"{error}; {feature} stays at {head[:12]}: fix the message, or the files in "
                f"{checkout}, then run `{rerun}` again"
            ) from None
        except Failure as error:
            way = merge_way(feature, feature, head, branch, checkout, rerun)
            raise Failure(f"{error}; {way}") from None
        check_line(ws, repo, feature, task, rerun, going)
        # The record can change during the check; the commit holds the change judged above.
        review.check_finish(ws, task, feature, ref, rerun, going, noted, judged)
        try:
            settle(ws, repo, feature, task, head, commit, remote, author, rerun)
            break
        except Moved as error:
            if rebuild:
                detail = f": {error.detail}" if error.detail else ""
                raise Failure(
                    f"{error.ref} moved again after the rebuild{detail}; {feature} stays at "
                    f"{git('rev-parse', f'refs/heads/{feature}', cwd=primary)[:12]} and the task's work stays in "
                    f"{checkout}: run `{rerun}` again"
                ) from None
            left = put_back(primary, checkout, feature, branch, commit)
            report.note(built=None, commit=None, committing=None)
            if left:
                raise Failure(
                    f"{error}; {feature} stays at {head[:12]}; {left}; then run `{rerun}` again"
                ) from None
            print(f"epc: {error}; building the task again onto its new head", flush=True)
    record_passed(ws, repo, feature, checkout, commit)
    print(f"epc: committed task {task} onto {feature} as {commit[:12]}", flush=True)
    return commit


def check_line(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task,
    rerun: str,
    going: str | None = None,
) -> None:
    """Refuses a task that its issue has as blocked or cancelled now, or whose feature ended,
    and an unread issue (tracking.failed_read)."""
    # tasks imports this module.
    from . import tasks

    try:
        _, issue, _ = task_issue(ws, task, rerun)
    except tracking.Unread as error:
        if error.host:
            tracking.failed_read(error.reference, error.reason, rerun, going, "line")
        return
    except (layout.LayoutError, config.ConfigError) as error:
        raise Failure(
            f"{error}; {feature} and the task stay as they were: run `{rerun}` again"
        ) from None
    tasks.check_going(ws, issue, task)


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
        error = push_commit(ws, repo, feature, commit, writer, rerun)
        if isinstance(error, Unpushed):
            raise Failure(
                f"{one_line(str(error))}; {feature} and the task stay as they were: run `{rerun}` again"
            )
        if error and origin_moved(primary, feature, head):
            raise Moved(f"origin/{feature}", str(error))
        if error:
            raise Failure(
                f"{error}; {feature} and the task stay as they were: once origin takes the "
                f"push, run `{rerun}` again"
            )
    try:
        shown(*FOLLOW, commit, cwd=feature_at, echo=True)
    except Failure as error:
        if not remote and git("rev-parse", f"refs/heads/{feature}", cwd=primary) != head:
            raise Moved(feature, str(error)) from None
        if not remote:
            raise Failure(
                f"{error}; {feature} stays at {head[:12]}: ask the user to clear what blocks the "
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
    ws: layout.Workspace, repo: str, task: layout.Task, feature: str, commit: str
) -> int:
    """Finishes task of ws's repo, on feature as commit already, committing nothing again.
    Where origin lacks commit and the push goes ahead,
    refuses first as check_line and review.check_finish do."""
    primary = layout.path(ws, repo)
    print(f"epc: task {task} is on {feature} as {commit[:12]} already")
    title = tracking.summary(git("log", "-1", "--format=%B", commit, cwd=primary))
    rerun = tracking.finish_command(task, feature)
    writer, opened = writer_of(ws, repo, rerun), []
    if has_origin(primary) and not writer.waiting:
        follow_origin(ws, repo, primary, feature, layout.path(ws, repo, feature), rerun)
        if unpushed(primary, feature):
            opened = check_at_work(ws, repo, feature, task, opened, rerun)
        if not pushed(primary, feature, commit):
            # review imports this module.
            from . import review

            check_line(ws, repo, feature, task, rerun)
            review.check_finish(ws, task, feature, None, rerun)
    writer.at_work = functools.partial(check_at_work, ws, repo, feature, task, opened, rerun)
    pushing = unpushed(primary, feature)
    return after_squash(ws, repo, feature, task, commit, title, pushing, writer)


def after_squash(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: layout.Task,
    commit: str,
    title: str,
    pushing: bool,
    writer: Writer,
) -> int:
    """Finishes a task commit as writer does.
    A waiting writer skips the push and the host steps.
    Returns the exit status; a failure raises, naming the epc task finish that redoes it."""
    rerun = tracking.finish_command(task, feature)
    if writer.waiting:
        held = (
            f"{feature} is not pushed, and its task line and PR are not updated"
            if pushing
            else f"the task line and PR of {feature} are not updated"
        )
        failed = [writer.waits(held, rerun, " again")]
    elif pushing:
        failed = push(
            ws,
            repo,
            feature,
            f"{feature} is not pushed, and its task line and PR are not updated: run `{rerun}` again",
            writer,
            rerun,
        )
    else:
        failed = []
    if not failed:
        failed += tracking.finish(ws, repo, feature, task, commit, title, rerun)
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
    ws: layout.Workspace, repo: str, feature: str, rerun: str, going: str | None = None
) -> list[provider.Details]:
    """The open PRs of feature in ws's repo by a core author, oldest first.
    Empty for a repo without a provider.
    Refuses unread PRs; with going, they are empty (tracking.failed_read)."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return []
    try:
        session = pulls_session(host, ws.root)
        return [
            pull for pull in session.head_pulls(own, feature, "open") if session.trusted_open(pull)
        ]
    except provider.HostError as error:
        tracking.failed_read(f"the PR of {feature}", error, rerun, going, "state")
        return []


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
    going: str | None = None,
) -> list[int]:
    """Refuses work on a feature whose PR is ready, or merged with none open:
    a push would make its deleted branch again.
    opened: the numbers of the PRs open as the command began; refuses where none is open now.
    A new branch may reuse a merged one's name: a merged PR is the feature's where it was open then.
    A merged upstream PR refuses where it belongs to the branch's issue and none is open there;
    an open one takes the push, whose commits a later send brings.
    Refuses unread PRs; with going, returns opened (tracking.failed_read).
    Returns the numbers of the open PRs."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return []
    try:
        session = pulls_session(host, ws.root)
        found = tracking.branch_pulls(session, own, feature, needed=going is None)
        found = [pull for pull in found if session.trusted(own, pull.author)]
        pulls = [pull for pull in found if pull.repo == own]
        sent = [pull for pull in found if pull.repo != own]
        gone = [pull for pull in sent if pull.state == "merged"]
        if gone and not {pull.state for pull in sent} & tracking.OPEN:
            held = tracking.read_feature(tracking.Issues(session, [own]), feature, own)
            gone = [pull for pull in gone if held and membership.belongs(session, pull, held)]
        else:
            gone = []
    except provider.HostError as error:
        tracking.failed_read(f"the PR of {feature}", error, rerun, going, "state")
        return list(opened)
    except (layout.LayoutError, config.ConfigError) as error:
        raise Failure(f"{error}; {feature} stays as it is: run `{rerun}` again") from None
    now = [pull for pull in pulls if pull.state in ("open", "draft")]
    check_draft(now, rerun)
    if not now:
        gone = [pull for pull in pulls if pull.state == "merged" and pull.number in opened] + gone
    if gone:
        raise Failure(merged_text(ws, repo, gone[-1], task, f"`{rerun}`")[0])
    if opened and not now:
        raise Failure(
            f"{own}#{opened[-1]}, the PR of {feature}, was closed meanwhile; "
            f"ask the user to reopen it, then run `{rerun}` again"
        )
    return [pull.number for pull in now]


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
    fetch: bool = False,
) -> tuple[str, str]:
    """(the base's branch name, its ref), as listed_base gives it, to merge into feature: base,
    else the branch the feature's PR targets, else the base the branch holds,
    else origin's default branch.
    A held base whose PR merged gives way to that PR's base (tracking.feature_base);
    a host failure there refuses, naming the rerun with the base given."""
    base = base or (pulls[-1].base if pulls else None)
    if not base:
        base = branch_config(primary, feature, BASE_KEY)
        try:
            base = base and tracking.feature_base(ws, repo, feature) or base
        except provider.HostError as error:
            assert base
            raise BaseUnread(
                f"cannot read the base of {feature}: {error}; run "
                f"`epc feature merge {shlex.quote(feature)} {shlex.quote(base)} --repo {repo}` "
                f"to merge {base}, or name another base",
                feature,
                str(error),
                error,
            ) from None
    found = base_of(primary, repo, base) if base else default_base(primary, repo)
    return listed_base(ws, repo, *found, fetch)


def change(
    ws: layout.Workspace, repo: str, issue: provider.Details, base: str | None = None
) -> provider.Details:
    """The feature of issue in a repo with an upstream, to read as its draft PR:
    issue with the feature's branch as head, origin's commit of it as sha, empty for none,
    and as base the one that merge takes.
    base: a branch to take in place of the base the issue names,
    whose fault raises one of tracking.BASE_FAULTS."""
    branch = tracking.title_branch(issue.title)
    assert branch is not None
    host, own = tracking.served(ws, repo)
    assert host is not None
    primary = layout.path(ws, repo)
    issues = tracking.Issues(provider.session_of(host, ws.root), [own])
    named = base_of(primary, repo, base or tracking.base_branch(issues, issue, ws, repo))
    base, _ = lasting_base(ws, repo, *named)
    ref = f"refs/remotes/origin/{branch}^{{commit}}"
    sha = read_git("rev-parse", "--verify", "--quiet", ref, cwd=primary) or ""
    return replace(issue, state="draft", head=branch, base=base, sha=sha)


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
    A clean merge runs no check.task; resume runs it.
    A conflict stops with the task worktree holding the merge, its base's lines shown.
    resume checks and finishes the merge committed there; abort drops it (abort_merge).
    The merge has no line on the feature issue: its commit carries no Task trailer.
    A feature holding base already, its head a merge on no ref of origin, is pushed:
    the push of a finished merge, redone.
    clean_only refuses, before anything changes, a base whose merges conflict with feature.
    Refuses a missing or unclean feature worktree before the task is cut.
    Where the feature worktree names a check, or for resume the task worktree a check.task,
    one check turn spans the steps from the read of the feature's head to its fast-forward,
    and for a new merge to the removal of the task folder."""
    ws = load(cwd)
    if clean_only and (resume or abort):
        raise Failure("--clean-only takes a new merge, not --continue or --abort")
    if resume or abort:
        if base is not None or repos:
            raise Failure(f"--{'continue' if resume else 'abort'} takes only the feature branch")
        if abort:
            return abort_merge(ws, feature)
        rerun = continue_command(feature)
        with finishing_merge(ws, feature, rerun):
            repo = task_repo(ws, feature, MERGE_TASK)
            check_draft(open_pulls(ws, repo, feature, rerun), rerun, cwd)
            author = writer_of(ws, repo, rerun)
            check_continue(ws, repo, feature)
            checkout = layout.path(ws, repo, feature, MERGE_TASK)
            command = commands_at(ws, repo, checkout).check_task
            merged = merge_turn(command, ws, repo, feature, checkout, continue_steps, rerun)
            return after_merge(ws, repo, feature, merged, author)
    chosen = chosen_repos(ws, list(repos), cwd or Path.cwd())
    if len(chosen) > 1:
        raise Failure(f"a merge changes one repo; name one of {', '.join(chosen)}")
    repo = chosen[0]
    primary = layout.path(ws, repo)
    rerun = shlex.join(
        [
            "epc",
            "feature",
            "merge",
            feature,
            *([base] if base else []),
            *(["--clean-only"] if clean_only else []),
            "--repo",
            repo,
        ]
    )
    with finishing_merge(ws, feature, rerun):
        check_merging(ws, repo, feature)
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(
            f"{repo} has no branch {feature}; run `epc feature start {feature} --repo {repo}`"
        )
    check_draft(open_pulls(ws, repo, feature, rerun), rerun, cwd)
    # Refuses before the wait for the check turn.
    writer_of(ws, repo, rerun)
    feature_at = layout.path(ws, repo, feature)
    command, start = None, primary
    if (feature_at / ".git").exists():
        command, start = commands_at(ws, repo, feature_at).check_feature, feature_at
    merge_turn(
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
    return 0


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
        raise Failure(f"{repo} has {branch}, a merge under way; {task_fixes(MERGE_TASK, feature)}")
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
) -> None:
    """The steps of a new merge, to the removal of its task folder;
    where the feature holds base already, only its push."""
    primary = layout.path(ws, repo)
    # Refuses rather than waits: a --continue may wait for the check turn these steps hold.
    with finishing_merge(ws, feature, rerun):
        if check_merging(ws, repo, feature):
            drop_merge(ws, [repo], feature)
    pulls = open_pulls(ws, repo, feature, rerun)
    check_draft(pulls, rerun)
    author, opened = writer_of(ws, repo, rerun), [pull.number for pull in pulls]
    at_work = functools.partial(check_at_work, ws, repo, feature, None, opened)
    if has_origin(primary) and not author.waiting:
        follow_origin(ws, repo, primary, feature, layout.path(ws, repo, feature), rerun)
    elif has_origin(primary):
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    name, named = merge_base_of(ws, repo, primary, feature, base, pulls, fetch=True)
    head = f"refs/heads/{feature}"
    try:
        if not base:
            name, named = lasting_base(ws, repo, name, named, fetch=True)
        # One commit from here on: another epc's fetch may move the ref.
        ref = git("rev-parse", "--verify", f"{named}^{{commit}}", cwd=primary)
        default = default_branch("origin", cwd=primary)
        way_on = f"run `{shlex.join(['epc', 'feature', 'merge', feature, str(default), '--repo', repo])}`"
        _, last = listed_base(ws, repo, str(default), f"refs/remotes/origin/{default}")
        if is_ancestor(primary, last, head):
            way_on = f"{feature} already has {default}"
        refused = finished(ws, repo, feature, head) or finished(ws, repo, name, ref, way_on)
        known = grafts(ws, repo, head, ref)
    except (provider.HostError, Failure) as error:
        raise Failure(
            f"cannot read the merged PRs of {repo}: {error}; run `{rerun}` again"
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
            raise Failure(f"{feature} of {repo} already has {name}")
        print(f"epc: {feature} of {repo} already has {name}; pushing {feature}")
        author.at_work = functools.partial(at_work, rerun)
        failed = push_merged(ws, repo, feature, name, author)
        if failed:
            raise Failure("; ".join(failed))
        return
    with replacing(primary, known) as env:
        # A squashed PR brought ref's commits: the merge tells git so and keeps feature's files.
        brought = not git("rev-list", "-1", ref, "--not", head, cwd=primary, env=env)
        paths = merge_tree(primary, head, ref, env=env)[1] if clean_only else []
    if paths:
        named = ["--repo", repo] if len(ws.repos) > 1 else []
        raise Failure(
            f"{feature}: conflicts with {name} in {some(paths)}; run "
            f"`{shlex.join(['epc', 'feature', 'merge', feature, *([base] if base else []), *named])}`"
        )
    check_feature_worktree(ws, repo, feature)
    failed = add_task(ws, repo, feature, MERGE_TASK)
    if failed:
        raise Failure("; ".join(failed))
    author.at_work = functools.partial(at_work, continue_command(feature))
    # Taken before make_merge ends the worktree's unfinished state, and held until it is gone.
    with finishing_merge(ws, feature, rerun):
        merged = make_merge(ws, repo, feature, name, ref, None if brought else known, author)
        after_merge(ws, repo, feature, merged, author)


def make_merge(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    name: str,
    ref: str,
    known: list[Graft] | None,
    author: Writer,
) -> dict[str, Any]:
    """Merges ref, the commit of the base name, in the merge's new worktree;
    returns as commit_merge does.
    known: the grafts to merge with; None where feature has ref's changes already."""
    primary, branch = layout.path(ws, repo), task_branch(feature, MERGE_TASK)
    checkout = layout.path(ws, repo, feature, MERGE_TASK)
    git("config", f"branch.{branch}.{BASE_KEY}", name, cwd=primary)
    git("config", f"branch.{branch}.{BASE_COMMIT_KEY}", ref, cwd=primary)
    then = (
        f"commit it in {checkout}, then run `epc feature merge --continue {shlex.quote(feature)}`"
    )
    message = merge_message(name, feature)
    try:
        with replacing(primary, known or []) as env:
            shown(
                *CONFLICT_STYLE,
                "merge",
                *(["-s", "ours"] if known is None else []),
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
            f"{then}; to drop the merge, run `epc feature merge --abort {shlex.quote(feature)}`"
        ) from None
    finally:
        git("worktree", "unlock", str(checkout), cwd=primary)
    try:
        shown("commit", "-q", "--no-edit", cwd=checkout, echo=True, env=author.author_env())
    except Failure as error:
        raise Failure(f"{error}; the merge is not committed: fix the failure, {then}") from None
    return commit_merge(ws, repo, feature, True, author)


def abort_merge(ws: layout.Workspace, feature: str) -> int:
    """Removes the merge's task folder, and with it MERGE_HEAD,
    and its branch in each repo holding that branch, as discard does.
    Waits for a --continue of the merge, and says where the merge has landed.
    Refuses where neither folder nor branch is left."""
    branch = task_branch(feature, MERGE_TASK)
    bases = {
        layout.path(ws, repo): branch_config(layout.path(ws, repo), branch, BASE_COMMIT_KEY)
        for repo in merge_repos(ws, feature)
    }
    with finishing_merge(ws, feature, abort_fix(feature), wait=True):
        landed = any(
            base and is_ancestor(primary, base, f"refs/heads/{feature}")
            for primary, base in bases.items()
        )
        said = f"the merge into {feature} has landed"
        repos = merge_repos(ws, feature)
        if not repos:
            raise Failure(said if landed else f"no merge into {feature} is under way")
        if landed:
            print(f"epc: {said}; removing what is left of it", flush=True)
        drop_merge(ws, repos, feature)
    if not landed:
        print(f"epc: dropped the merge into {feature}; {feature} stays as it is")
    return 0


def merge_repos(ws: layout.Workspace, feature: str) -> list[str]:
    """The repos to drop the merge into feature in: those with its branch.
    The folder may outlast the branch, as a merge's own removal ends with the peers:
    then any one repo, whose drop takes the folder."""
    ref = f"refs/heads/{task_branch(feature, MERGE_TASK)}"
    cloned = [repo for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()]
    repos = [repo for repo in cloned if has_ref(layout.path(ws, repo), ref)]
    if not repos and (layout.task_home(ws, feature) / MERGE_TASK).is_dir():
        return cloned[:1]
    return repos


def drop_merge(ws: layout.Workspace, repos: Iterable[str], feature: str) -> None:
    rerun = shlex.join(["epc", "feature", "merge", "--abort", feature])
    dropping = [(repo, discarding(ws, repo, feature, rerun, MERGE_TASK)) for repo in repos]
    failed = [
        failure for repo, held in dropping for failure in discard(ws, repo, feature, held, rerun)
    ]
    if failed:
        raise Failure("; ".join(failed))


def continue_command(feature: str) -> str:
    return f"epc feature merge --continue {shlex.quote(feature)}"


def merge_redo(ws: layout.Workspace, repo: str, feature: str, base: str) -> str:
    """The fix that drops the merge and makes it again; a merge made by hand knows no graft."""
    named = ["--repo", repo] if len(ws.repos) > 1 else []
    abort = shlex.join(["epc", "feature", "merge", "--abort", feature])
    redo = shlex.join(["epc", "feature", "merge", feature, base, *named])
    return f"run `{abort}`, then `{redo}`"


def check_continue(ws: layout.Workspace, repo: str, feature: str) -> str:
    """Refuses a task or feature worktree unfit to finish the merge; returns the base."""
    checkout = layout.path(ws, repo, feature, MERGE_TASK)
    if in_progress(checkout, "MERGE_HEAD"):
        raise Failure(
            f"{checkout} has a merge under way; resolve the merge, then run "
            f"`git -C {shlex.quote(str(checkout))} commit --no-edit`"
        )
    check_worktrees(ws, repo, feature, checkout)
    branch = task_branch(feature, MERGE_TASK)
    base = branch_config(layout.path(ws, repo), branch, BASE_KEY)
    if base is None:
        raise Failure(
            f"{branch} of {repo} does not record which base it merged; run "
            f"`epc feature merge --abort {shlex.quote(feature)}`"
        )
    return base


def continue_steps(
    ws: layout.Workspace, report: Report, repo: str, feature: str, rerun: str
) -> dict[str, Any]:
    """The steps of --continue; returns as commit_merge does."""
    pulls = open_pulls(ws, repo, feature, rerun)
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
        print(f"epc: {feature} already has the merge of {base} as {held[0][:12]}")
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
            f"{branch} has no merge of {base} on the head of {feature}; "
            + merge_redo(ws, repo, feature, base)
        )
    if len(commits) > 1:
        assert merged is not None
        raise Failure(
            f"{branch} has {len(commits)} commits on {feature}, which takes only the merge commit; run "
            f"`git -C {shlex.quote(str(checkout))} reset --soft {merged[:12]} && "
            f"git -C {shlex.quote(str(checkout))} commit --amend --no-edit`"
        )
    commit = commits[0]
    if not built:
        try:
            check_standing(ws, repo, checkout)
        except Failure as error:
            raise Failure(
                f"{error}; {feature} stays as it is: fix the failure in {checkout}, then run "
                f"`git -C {shlex.quote(str(checkout))} add -A && git -C {shlex.quote(str(checkout))} commit --amend --no-edit`, then "
                f"`epc feature merge --continue {shlex.quote(feature)}`"
            ) from None
    git_in = f"git -C {shlex.quote(str(checkout))}"
    fix = (
        f"take it out of the files in {checkout}, or out of the message, then run "
        f"`{git_in} add -A && {git_in} commit --amend --reset-author -m {tracking.MESSAGE}`"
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
        error = push_commit(ws, repo, feature, commit, writer, continue_command(feature))
        if isinstance(error, Unpushed):
            raise Failure(
                f"{one_line(str(error))}; {feature} and the merge in {checkout} stay as they were: "
                f"run `{continue_command(feature)}` again"
            )
        if error and origin_moved(primary, feature, feature_head):
            follow_origin(ws, repo, primary, feature, feature_at, continue_command(feature))
            raise Failure(
                f"origin/{feature} moved: {error}; the merge stays in {checkout}: "
                + merge_redo(ws, repo, feature, base)
            )
        if error:
            raise Failure(
                f"{error}; {feature} and the merge in {checkout} stay as they were: once origin "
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
    ws: layout.Workspace, repo: str, feature: str, merged: dict[str, Any], writer: Writer
) -> int:
    """Pushes feature where its steps left that, and removes the merge's task folder.
    merged: commit_merge's value."""
    failed = push_merged(ws, repo, feature, merged["base"], writer) if merged["push"] else []
    try:
        remove_folders(ws, [feature], continue_command(feature), MERGE_TASK, echo=True)
    except Failure as error:
        failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0


def push_merged(
    ws: layout.Workspace, repo: str, feature: str, base: str, writer: Writer
) -> list[str]:
    """Pushes feature of ws's repo, holding its merge of base, as writer does.
    Returns the failures, each naming the epc feature merge that pushes it."""
    rerun = shlex.join(["epc", "feature", "merge", feature, base, "--repo", repo])
    if writer.waiting:
        return [writer.waits(f"{feature} is not pushed", rerun)]
    return push(ws, repo, feature, f"run `{rerun}`", writer, rerun)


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
            f"{branch} merges a signed tag, which the copy authored by the agents' login would lose; {redo}"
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
        raise Failure(f"{shlex.join(command)}: {one_line(run.stderr.decode(errors='replace'))}")
    made = run.stdout.decode().strip()
    shown("update-ref", f"refs/heads/{branch}", made, commit, cwd=checkout, echo=True)
    return made


def record_checked(ws: layout.Workspace, repo: str, feature: str, commit: str) -> None:
    git("config", f"branch.{feature}.{CHECKED_KEY}", commit, cwd=layout.path(ws, repo))


def own_feature_check(ws: layout.Workspace, repo: str, checkout: Path) -> str | None:
    """The command of check.feature, where checkout's own epicycle.json names one:
    its files then hold the command."""
    if not (checkout / layout.CONFIG).is_file():
        return None
    return commands_at(ws, repo, checkout).check_feature


def takes_host_checks(
    ws: layout.Workspace, repo: str, commands: config.Config, commit: str
) -> bool:
    """Whether the host's checks are the full check of a PR of repo at commit,
    whose config is commands.
    False for a commit that the primary checkout lacks."""
    return not commands.names_feature_check and host_checks_usable(ws, repo, commit)


def host_checks_usable(ws: layout.Workspace, repo: str, commit: str) -> bool:
    """Whether the host's checks would be that full check without a named check.feature."""
    if tracking.upstream_of(ws, repo) is not None:
        return False
    listed = read_git(
        *("ls-tree", "-z", "--name-only", commit, ".github/workflows/"), cwd=layout.path(ws, repo)
    )
    return any(name.endswith((".yml", ".yaml")) for name in (listed or "").split("\0"))


def record_passed(
    ws: layout.Workspace, repo: str, feature: str, checkout: Path, commit: str
) -> None:
    """Records commit, whose files passed checkout's check.task,
    where that is the check.feature they hold and the host's checks are not the full check."""
    commands, command = commands_at(ws, repo, checkout), own_feature_check(ws, repo, checkout)
    if takes_host_checks(ws, repo, commands, commit):
        return
    if command and command == commands.check_task:
        record_checked(ws, repo, feature, commit)


def check(feature: str, repos: Sequence[str] = (), cwd: str | Path | None = None) -> int:
    """Runs checkout.setup, then check.feature, in the feature worktree of feature,
    recording the head it passed on, read in the check turn, as branch.<feature>.epc-checked.
    Where the repo's own epicycle.json names check.feature and the record holds the head's files,
    records the head and runs neither.
    Refuses, before any check runs, a worktree missing, detached,
    off feature or holding uncommitted changes, and a config commands_at refuses.
    A repo without a check to run says so, and records its head
    unless the host's checks are its full check; refuses where no other repo is left.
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
        raise Failure(f"no repo has the branch {feature}; run `epc feature start {feature}`")
    for repo in chosen:
        fix = shlex.join(["epc", "feature", "start", feature, "--repo", repo])
        if not has_ref(layout.path(ws, repo), f"refs/heads/{feature}"):
            raise Failure(f"{repo} has no branch {feature}; run `{fix}`")
        check_feature_worktree(ws, repo, feature)
    hosted = {
        repo: f"{repo} has no check.task or check.feature to run; GitHub's checks are its full check"
        for repo in chosen
        if (commands := commands_at(ws, repo, layout.path(ws, repo, feature))).check_feature is None
        and takes_host_checks(ws, repo, commands, f"refs/heads/{feature}")
    }
    if len(hosted) == len(chosen):
        raise Failure("; ".join(hosted.values()))
    for repo in chosen:
        if repo in hosted:
            print(f"epc: {hosted[repo]}")
            continue
        primary, at = layout.path(ws, repo), layout.path(ws, repo, feature)
        head = git("rev-parse", "HEAD", cwd=at)
        checked = branch_config(primary, feature, CHECKED_KEY)
        if checked and own_feature_check(ws, repo, at) and same_files(primary, checked, head):
            record_checked(ws, repo, feature, head)
            print(
                f"epc: {feature} of {repo} passed the local check on {checked[:12]}, which has the same files "
                f"as its head; to run it anyway, run `epc check --feature` in {at}"
            )
            continue
        command = commands_at(ws, repo, at).check_feature
        try:
            head = run_held(command, ws, at, Report(), check_steps, repo=repo, feature=feature)
        except (TurnRefused, StepsEnded) as error:
            raise Failure(
                f"{error}; {head[:12]} of {feature} in {repo} stays unchecked; run `epc feature check "
                f"{shlex.quote(feature)}` again"
            ) from None
        record_checked(ws, repo, feature, head)
        print(f"epc: checked {feature} of {repo} at {head[:12]}")
    return 0


def check_steps(ws: layout.Workspace, report: Report, repo: str, feature: str) -> str:
    """The steps of a feature check; returns the head its check passed on."""
    check_feature_worktree(ws, repo, feature)
    at = layout.path(ws, repo, feature)
    head = git("rev-parse", "HEAD", cwd=at)
    try:
        return check_standing(ws, repo, at, kind="feature")
    except CheckFailed as error:
        raise Failure(
            f"{error} on {head[:12]} of {feature} in {repo}, which stays unchecked; finish a fix task, then "
            f"run `epc feature check {shlex.quote(feature)}` again"
        ) from None
    except Failure as error:  # A failed setup, or files that did not stand still.
        raise Failure(
            f"{error}; {head[:12]} of {feature} in {repo} stays unchecked; run `epc feature check "
            f"{shlex.quote(feature)}` again"
        ) from None
