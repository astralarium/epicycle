"""The history of merged PRs: what of a branch reached its base."""

from __future__ import annotations

import contextlib
import datetime
import itertools
import os
import shlex
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from . import config
from . import layout
from . import provider
from . import tracking
from . import workspace
from .git import Failure
from .git import default_base
from .git import default_branch
from .git import git
from .git import has_commit
from .git import has_origin
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import plain_commit
from .git import read_git
from .git import same_files
from .git import shown
from .git import stale_base


def fetch_upstream(primary: Path) -> None:
    """Fetches upstream and records the default branch its HEAD names now;
    this fetch of origin and each later one bring the records of the sends."""
    if has_origin(primary):
        workspace.keep_sends(primary)
    git("fetch", "-q", "--prune", config.UPSTREAM, cwd=primary)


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


class Unread(Failure):
    """The host, an origin or a base went unread; a rerun may succeed.
    cause: what went unread and why.
    error: the host's, None for an origin.
    rerun: the command to run again; empty where cause says what to do, or nothing does.
    The message names no rerun where error is lasting."""

    def __init__(
        self, cause: str, error: provider.HostError | None = None, rerun: str = ""
    ) -> None:
        again = rerun and not (error and error.lasting)
        super().__init__(f"{cause}; run `{rerun}` again" if again else cause)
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
    """The commits that some start commits have and a ref lacks."""

    times: dict[str, int]  # commit -> its time
    parents: dict[str, list[str]]  # commit -> the commits it holds directly

    def held(self, starts: Iterable[str]) -> set[str]:
        """The commits reachable from `starts`, among those of this Past."""
        out: set[str] = set()
        ahead = list(starts)
        while ahead:
            commit = ahead.pop()
            if commit in self.parents and commit not in out:
                out.add(commit)
                ahead += self.parents[commit]
        return out


def commits_past(primary: Path, starts: Sequence[str], ref: str, known: Sequence[Graft]) -> Past:
    """The commits reachable from `starts` and not from `ref`.
    A commit that is a graft in `known` also counts the graft's parents as its own."""
    log = git("log", "--format=%H %ct %P", *starts, "--not", ref, cwd=primary)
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
    log = git("log", "--format=%H %ct", *args, cwd=primary)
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
    tip, default = (git("rev-parse", f"{rev}^{{commit}}", cwd=primary) for rev in (tip, merged.ref))
    if tip == default:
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
