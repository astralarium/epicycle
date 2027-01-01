"""`epc next`: the steps the workspace's state calls for, in order, and the work in progress."""

from __future__ import annotations

import contextlib
import functools
import itertools
import math
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import TextIO

from . import body
from . import config
from . import epic
from . import fields
from . import history
from . import items
from . import launcher
from . import layout
from . import membership
from . import orchestrator
from . import provider
from . import quiet
from . import review
from . import send
from . import tasks
from . import tracking
from . import work
from . import worktree
from .feature import BaseUnread
from .feature import change
from .feature import merge_base_of
from .feature import merge_running
from .feature import merge_started
from .git import Failure
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor
from .git import merge_tree
from .git import task_branch
from .git import uncommitted_lines
from .tracking import short
from .watch import shifted

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Container
    from collections.abc import Generator

    # (a read of a head's checks as the plan made it, what the plan read)
    Unpassed = tuple[Callable[[], provider.Checks | None], provider.Checks]


# A STANDING step stays until someone acts; the text of a NOTE changes with each step taken.
SYNC, STANDING, NOTE, DRAFT, MARK, CONTINUE, CONFLICT, CLEAN, START = range(1, 10)
READY = "open"
IN_PROGRESS = "In progress:"
# Seconds until a plan reads again what the host refused.
REFUSED_WAIT = 600
NO_AUTOPILOT = "no autopilot runs in this workspace; run `epc autopilot`"
Unread = history.Unread


class Step:
    """One due step.

    kind              which of the steps it is, 1 to 9 in the order they are due
    item              the item, branch, repo or task it names; empty where reason names it
    reason            why it is due
    args              the arguments of its epc command, none where no one command is its fix
    for_orchestrator  whether the orchestrator takes it
    """

    def __init__(
        self,
        kind: int,
        item: str,
        reason: str,
        args: list[str],
        for_orchestrator: bool = False,
    ) -> None:
        self.kind, self.item, self.reason, self.args = kind, item, reason, args
        self.for_orchestrator = for_orchestrator

    @property
    def holds(self) -> bool:
        """Whether it holds back the clean merges."""
        return self.for_orchestrator and self.kind in (DRAFT, MARK, CONTINUE, CONFLICT)

    def command(self) -> str:
        return shlex.join(["epc", *self.args])

    def line(self) -> str:
        line = f"{self.item}: {self.reason}" if self.item else self.reason
        return f"{line}; run `{self.command()}`" if self.args else line


@contextlib.contextmanager
def unread(host: provider.GitHub, command: str = "epc next") -> Generator[None]:
    try:
        yield
    except provider.HostError as error:
        raise Unread(f"cannot read {host.name}: {error}", error, command) from None
    except Unread as error:
        raise Unread(error.cause, error.error, command) from None


class Feature:
    """A feature worktree of the workspace and the host's items for its branch.

    repo, own  the repo's name in the workspace and its owner/repo
    root       the feature worktree
    pull       the newest open PR of the branch by a core author; None for none
    issue      its open feature issue; None for none
    doubled    the refusal where two open issues name the branch, else None
    owned      whether this workspace holds the feature (see Reading.load)
    moved      that the issue holding the feature's work was transferred; else empty
    tasks      the task worktrees of the feature
    upstream   whether the repo has an upstream, to which the feature goes without a PR
    """

    def __init__(
        self,
        ws: layout.Workspace,
        repo: str,
        own: str,
        branch: str,
        root: Path,
        session: provider.Session,
        tasks: list[layout.Place],
    ) -> None:
        self.ws = ws
        self.repo, self.own, self.branch, self.root, self.session, self.tasks = (
            repo,
            own,
            branch,
            root,
            session,
            tasks,
        )
        self.primary = layout.path(ws, repo)
        self.upstream = tracking.upstream_of(ws, repo) is not None
        self.pull: provider.Details | None = None
        self.issue: provider.Details | None = None
        self.doubled: tracking.Doubled | None = None
        self.owned = False
        self.moved = ""

    @property
    def opened_pull(self) -> provider.Details:
        """pull, for a feature that holds one."""
        assert self.pull is not None
        return self.pull

    def ready(self) -> bool:
        """Whether its issue asks the user to send it upstream or its PR is ready."""
        return self.to_send() or (self.pull is not None and self.pull.state == READY)

    def to_send(self) -> bool:
        return self.upstream and self.issue is not None and send.asked(self.issue) is not None

    def base_stale(self, command: str = "epc next") -> bool:
        """Whether this workspace owns the feature and its PR's recorded base is stale.
        Raises Unread, naming command as the rerun."""
        if not self.owned or self.pull is None:
            return False
        with unread(self.session.host, command):
            return history.stale(self.ws, self.repo, self.pull)

    def base_due(self, reading: Reading) -> str | None:
        """Why epc sync sets the base of the feature's PR; None where it does not,
        as where the base has an open PR."""
        if self.base_stale():
            return "GitHub has a stale base for the PR"
        if self.owned and self.pull is not None:
            if any(pull.head == self.pull.base for pull in reading.pulls(self.session, self.own)):
                return None
            with unread(self.session.host):
                if tracking.moves_base(reading.issues(self.session, self.own), self.pull):
                    return f"its base {self.pull.base} merged"
        return None

    def merging(self) -> bool:
        return any(place.task == worktree.MERGE_TASK for place in self.tasks)


class Epic:
    """An open epic: its issue, its sub-issues in order
    and pulls, the key of each -> its feature's open PRs,
    empty for a feature that is closed or in a repo that the workspace does not list."""

    def __init__(
        self,
        session: provider.Session,
        issue: provider.Details,
        subs: list[provider.Details],
        pulls: dict[tuple[str, int], list[provider.Details]],
    ) -> None:
        self.session, self.issue, self.subs, self.pulls = session, issue, subs, pulls

    def contains(self, pull: provider.Details) -> bool:
        return any(held.key == pull.key for found in self.pulls.values() for held in found)


class Move:
    """A head a feature lacks: its branch name,
    the branch to name in the command (None for the base),
    its tip and the paths it conflicts in."""

    def __init__(self, name: str, argument: str | None, tip: str, paths: list[str]) -> None:
        self.name, self.argument, self.tip, self.paths = name, argument, tip, paths


class Reading:
    """The host's and the workspace's state, read once.
    command: the one an unread host's message says to run again.
    behind: a line for each upstream, or PR there, that due left unread."""

    def __init__(self, ws: layout.Workspace, command: str = "epc next") -> None:
        self.behind: list[str] = []
        self.ws, self.command, self.sessions, self.cache = ws, command, {}, {}

    def session(self, host: provider.GitHub) -> provider.Session:
        if host.name not in self.sessions:
            with unread(host, self.command):
                self.sessions[host.name] = provider.session_of(host, self.ws.root)
        return self.sessions[host.name]

    def pulls(self, session: provider.Session, repo: str) -> list[provider.Details]:
        """The open PRs of repo by a core author, not from a fork."""
        found = self.cache.setdefault(("pulls", repo.lower()), None)
        if found is None:
            with unread(session.host, self.command):
                found = [
                    pull
                    for pull in session.open_pulls(repo)
                    if not pull.fork and session.trusted_open(pull)
                ]
            self.cache[("pulls", repo.lower())] = found
        return found

    def issues(self, session: provider.Session, repo: str) -> tracking.Issues:
        return self.cache.setdefault(("issues", repo.lower()), tracking.Issues(session, [repo]))

    @functools.cached_property
    def features(self) -> list[Feature]:
        found = list(self.folders())
        for feature in found:
            self.load(feature)
        return found

    def folders(self) -> Generator[Feature]:
        """The Feature of each feature worktree, yet to load."""
        places = list(layout.checkouts(self.ws))
        tasks = {}
        for place in places:
            if place.kind == "task":
                tasks.setdefault((place.repo, place.folder), []).append(place)
        for place in places:
            if place.kind != "feature" or place.task is not None or place.folder is None:
                continue
            # A place of a kind is a checkout of a repo.
            assert place.repo is not None and place.root is not None
            host, own = tracking.served(self.ws, place.repo)
            primary = layout.path(self.ws, place.repo)
            if host is None or not (primary / ".git").is_dir():
                continue
            if worktree.has_branch(primary, place.folder):
                yield Feature(
                    self.ws,
                    place.repo,
                    own,
                    place.folder,
                    place.root,
                    self.session(host),
                    tasks.get((place.repo, place.folder), []),
                )

    def load(self, feature: Feature) -> None:
        """Reads a feature's PR and issue and judges whether this workspace owns it.
        Where agents have an identity, a feature issue's Owner line names its orchestrator,
        and an open PR without an open issue is this workspace's where owned_body passes it;
        without, an open PR of the branch or a feature issue holds it.
        A feature whose issue was transferred has no owner."""
        session = feature.session
        pulls = sorted(
            (pull for pull in self.pulls(session, feature.own) if pull.head == feature.branch),
            key=lambda pull: pull.number,
        )
        feature.pull = pulls[-1] if pulls else None
        with unread(session.host, self.command):
            try:
                feature.issue = self.issues(session, feature.own).feature(
                    feature.branch, feature.own
                )
            except tracking.Doubled as error:
                feature.doubled = error
            if feature.issue is None and not feature.doubled:
                issues = self.issues(session, feature.own)
                try:
                    tracking.work_issues(issues, feature.own, feature.branch, feature.pull)
                except provider.HostError as error:
                    if error.status != provider.TRANSFERRED:
                        raise
                    feature.moved = str(error)
                    return
            if not session.identified():
                feature.owned = any((feature.pull, feature.issue, feature.doubled))
            elif feature.doubled:
                feature.owned = all(
                    tracking.other_owner(session, issue.body) is None
                    for issue in feature.doubled.issues
                )
            elif feature.issue is None:
                # Its work's issue may name another orchestrator.
                feature.owned = feature.pull is not None and (
                    tracking.owned_body(session, feature.pull, self.issues(session, feature.own))
                    is None
                )
            else:
                feature.owned = orchestrator.same(
                    tracking.owner_of(feature.issue.body), tracking.own_name(session)
                )

    def opened(self, session: provider.Session, repo: str) -> list[provider.Details]:
        """The open issues of repo; none for a repo the host cannot find."""
        with unread(session.host, self.command):
            try:
                return self.issues(session, repo).opened(repo)
            except provider.HostError as error:
                if error.status not in epic.GONE:
                    raise
                return []

    def open_features(self, session: provider.Session, repo: str) -> list[provider.Details]:
        """The open feature issues of repo."""
        return self.issues(session, repo).features() if self.opened(session, repo) else []

    def misassigned(self) -> list[tuple[str, str]]:
        """(issue, why) of each open issue of the workspace's repos
        whose assignment epc sync corrects."""
        out = []
        for host in provider.PROVIDERS:
            for repo in dict.fromkeys(epic.workspace_repos(self.ws.root, host)):
                session = self.session(host)
                opened = self.opened(session, repo)
                with unread(host, self.command):
                    for issue in opened if session.user is not None else []:
                        change = items.wrong_assignee(session, issue)
                        # The reason names the issue: the autopilot runs a command again
                        # only for another reason.
                        if change == "assign":
                            why = f"nobody is assigned to {issue.reference}, which has an unchecked item"
                        elif change == "unassign":
                            why = (
                                f"{session.user} is assigned to {issue.reference}, "
                                "which has no unchecked item"
                            )
                        else:
                            continue
                        out.append((issue.reference, why))
        return out

    def epics(self) -> list[Epic]:
        """Each open epic of the workspace's repos that has an open feature there
        or a completed sub-issue, in the repos' order, then by number."""
        found = []
        for host in provider.PROVIDERS:
            repos = list(dict.fromkeys(epic.workspace_repos(self.ws.root, host)))
            parents = {
                membership.key(feature.parent)
                for repo in repos
                for feature in self.open_features(self.session(host), repo)
                if feature.parent
            }
            for repo in repos:
                session = self.session(host)
                for issue in sorted(self.opened(session, repo), key=lambda issue: issue.number):
                    if issue.key not in parents and not issue.completed_subs:
                        continue
                    with unread(host, self.command):
                        subs = epic.subs_of(session, issue)
                    pulls = {
                        sub.key: epic.claims(session, sub, self.pulls(session, sub.repo))
                        if sub.state == "open"
                        and epic.feature_head(session, sub) is not None
                        and worktree.origin_repo(self.ws, sub.repo) is not None
                        else []
                        for sub in subs
                    }
                    if subs:
                        found.append(Epic(session, issue, subs, pulls))
        return found


def refused_repo(reading: Reading) -> Failure | None:
    """The refusal, with its fix, of the first listed repo whose own read gets a 404
    or a lasting 403; None where each repo reads."""
    for host in provider.PROVIDERS:
        for name, own in (epic.workspace_names(reading.ws.root, host) or {}).items():
            if own is None:
                continue
            with unread(host, reading.command):
                session = reading.session(host)
                if session.tokens:
                    # A refused token is no refusal of the repo.
                    session.tokens.token(own, False)
                try:
                    session.default_branch(own)
                except provider.HostError as error:
                    # A note names a fix of its own.
                    if error.status not in (403, 404) or error.note:
                        raise
                    return Failure(
                        f"cannot read {name}: {error}; ask the user to give the login that reads "
                        f"it access to {own}, correct repos.{name}.remotes.origin in "
                        f"{reading.ws.root / config.CONFIG}, or delete repos.{name} there"
                    )
    return None


def over(held: Epic) -> Step | None:
    """The orchestrator's step for an open epic whose features are all closed, one as completed.
    An open sub-issue whose title names a branch is a feature, whoever wrote it.
    None for any other epic, and where another orchestrator owns the feature completed last."""
    session, issue = held.session, held.issue
    completed = epic.completed(session, held.subs)
    if (
        any(sub.state == "open" and tracking.title_branch(sub.title) for sub in held.subs)
        or not completed
        or tracking.other_owner(session, max(completed, key=lambda sub: sub.closed).body)
    ):
        return None
    item, gap = issue.reference, None
    try:
        rounds = review.held_record(review.Review(session, issue, "epic", item)).rounds
    except review.Unknown as error:
        return Step(NOTE, item, str(error), [], True)
    except Failure as error:
        asks_review, gap = False, review.Gap(str(error))
    else:
        # A feature sent upstream leaves no merged PR for a review to read.
        asks_review = not rounds and not all(
            tracking.goes_upstream(session, sub.repo) for sub in completed
        )
        if rounds:
            again = f"epc review record {item} {review.flags('epic', rounds)}"
            gap = review.defect_gap("the epic review", item, rounds, again)
    return Step(NOTE, item, ending(issue, held.subs, asks_review, gap), [], True)


def ending(
    issue: provider.Details,
    subs: list[provider.Details],
    asks_review: bool,
    gap: review.Gap | None,
) -> str:
    """What is left to do for the epic issue, whose features are over,
    up to its close, which waits for gap, that of its review."""
    left = ", ".join(
        short(sub.repo, sub.number, issue.repo)
        for sub in subs
        if sub.state == "open" and not body.pending(sub.body)
    )
    checked = (
        " and its own items under Needs attention are checked" if body.pending(issue.body) else ""
    )
    parts = [
        "its features are over",
        f"have it reviewed with `epc review view {issue.reference}` and settle the defects"
        if asks_review
        else "",
        ": ".join(filter(None, (gap.reason, gap.fix))) if gap else "",
        f"raise an item on or close {left}" if left else "",
        ""
        if gap
        else f"once no sub-issue is open{checked}, run `{tracking.state_command(issue, 'closed')}`",
    ]
    return "; ".join(filter(None, parts))


def unplaced(
    ws: layout.Workspace, session: provider.Session, issue: provider.Details
) -> tuple[Step | None, bool]:
    """(the step of an open feature of this orchestrator that has no worktree here,
    whether its PR ended or went unread).
    The step, whatever the feature's tasks or its send: to end it where its PR ended,
    else to start it.
    No step for any other feature, while an item of a merged one waits
    and while its upstream PR is unread."""
    if not orchestrator.same(tracking.owner_of(issue.body), tracking.own_name(session)):
        return None, False
    repo, branch = worktree.origin_repo(ws, issue.repo), epic.feature_head(session, issue)
    assert repo is not None and branch is not None  # an open feature of a repo of ws
    primary, root = layout.path(ws, repo), layout.path(ws, repo, branch)
    if not (primary / ".git").is_dir() or ((root / ".git").exists() and not worktree.is_peer(root)):
        return None, False
    with unread(session.host):
        try:
            pull, line = tracking.merged_issue(session, issue)
        except Failure as error:
            why = f"cannot read its PRs: {error}"
            return Step(STANDING, issue.reference, why, [], True), True
        if pull:
            return Step(STANDING, "", line, [], True) if line else None, True
        read, sent = tracking.read_sent(session, ws, repo, issue)
        if not read:
            return None, False  # A note names the unread upstream PR.
        closed = sent if sent and sent.state == "closed" else None
        closed = closed or tracking.closed_pull(session, issue.repo, branch, issue)
    if closed:
        line = tracking.closed_line(ws, repo, branch, issue, closed)
        return Step(STANDING, "", line, [], True), True
    item = tracking.fix_item(ws, issue)
    drop = shlex.join(["epc", "plan", "move", item, "--backlog"])
    reason = f"your feature {branch} has no worktree here (`{drop}` gives it up)"
    return Step(NOTE, issue.reference, reason, ["feature", "start", item], True), False


def notes(
    ws: layout.Workspace,
    reading: Reading,
    epics: list[Epic],
    quiet_times: list[str],
) -> tuple[list[Step], set[tuple[str, int]]]:
    """(a step for each epic that is over, then for each unplaced and each quiet feature
    of the workspace's repos; the key of each issue whose PR unplaced finds ended or unread).
    quiet_times gets the next time one falls quiet, where one does."""
    out = [step for step in map(over, epics) if step is not None]
    ended = set()
    known = [sub for held in epics for sub in held.subs]
    for host in provider.PROVIDERS:
        issues = []
        for repo in dict.fromkeys(epic.workspace_repos(ws.root, host)):
            issues += reading.open_features(reading.session(host), repo)
        if not issues:
            continue
        session = reading.session(host)
        for issue in issues:
            step, over_or_unread = unplaced(ws, session, issue)
            out += [step] if step else []
            if over_or_unread:
                ended.add(issue.key)
        found, falls = quiet.quiet_features(
            session, issues, functools.partial(reading.pulls, session), known
        )
        quiet_times += [falls] if falls else []
        for held in found:
            repo = worktree.origin_repo(ws, held.issue.repo)
            branch = epic.feature_head(session, held.issue)
            assert repo is not None and branch is not None  # an open feature of a repo of ws
            take = tracking.add_command(ws, repo, branch, take=True)
            why = f"quiet since {held.since[:10]}, owned by {held.owner}; if the user asks, run `{take}`"
            out.append(Step(NOTE, held.issue.reference, why, [], True))
    return out, ended


def epic_of(epics: list[Epic], pull: provider.Details) -> Epic | None:
    return next((held for held in epics if held.contains(pull)), None)


def moves(
    ws: layout.Workspace, feature: Feature, ready: list[provider.Details], left: Container[str] = ()
) -> list[Move]:
    """The moved heads the feature takes,
    its base first then the PRs of ready whose head the primary holds:
    each head holding commits the feature lacks, with the paths it conflicts in.
    A finished base gives way to the default branch, and a finished head is left out.
    A base or a head that names no ref in the primary, or whose branch is in left, is left out."""
    primary, local = feature.primary, f"refs/heads/{feature.branch}"
    heads = []
    try:
        name, ref = merge_base_of(
            ws, feature.repo, primary, feature.branch, None, [feature.pull] if feature.pull else []
        )
        if name not in left:
            heads.append((name, None, ref))
    except BaseUnread as error:
        cause = f"cannot read the base of {error.feature}: {error.why}"
        raise Unread(cause, error.error, "epc next") from None
    except Failure:
        pass
    for pull in ready:
        if (
            pull.head == feature.branch
            or pull.head in left
            or any(pull.head == name for name, _, _ in heads)
            or not has_commit(primary, pull.sha)
        ):
            continue
        try:
            name, ref = worktree.base_of(primary, feature.repo, pull.head)
        except Failure:
            continue
        if is_ancestor(primary, pull.sha, ref):
            heads.append((name, pull.head, ref))
    found = []
    for name, argument, ref in heads:
        with unread(feature.session.host):
            if argument is None:
                try:
                    name, ref = history.lasting_base(ws, feature.repo, name, ref)
                except Unread:
                    raise
                except Failure:
                    continue
            elif history.finished(ws, feature.repo, name, ref):
                continue
            if is_ancestor(primary, ref, local):
                continue
            known = history.grafts(ws, feature.repo, local, ref)
        with history.replacing(primary, known) as env:
            paths = merge_tree(primary, local, ref, env=env)[1]
        found.append(Move(name, argument, git("rev-parse", ref, cwd=primary), paths))
    return found


def next_to_merge(feature: Feature, epics: list[Epic]) -> bool:
    """Whether the feature's draft PR is the first draft of its repo in its epic's merge order,
    other waiting drafts aside, or outside any epic."""
    held = epic_of(epics, feature.opened_pull)
    if held is None:
        return True
    waiting = {
        pull.key for sub in held.subs if items.waits(sub.body) for pull in held.pulls[sub.key]
    }
    drafts = [
        pull
        for sub in held.subs
        for pull in held.pulls[sub.key]
        if pull.state == "draft"
        and pull.repo.lower() == feature.own.lower()
        and (pull.key == feature.opened_pull.key or pull.key not in waiting)
    ]
    return drafts[0].key == feature.opened_pull.key


def takes_base(ws: layout.Workspace, feature: Feature) -> bool:
    """Whether a waiting PR's feature takes its base before the mark:
    its head lacks a grafted commit of the base, and it holds no other open PR."""
    session, pull = feature.session, feature.opened_pull
    with unread(session.host):
        return bool(history.lacked_grafts(ws, feature.repo, pull)) and not items.holders(
            session, pull, ws.root
        )


def takes_clean(feature: Feature, epics: list[Epic], due: bool = False) -> bool:
    """Whether the feature takes the clean moves: its feature worktree is clean and on its branch,
    no finish is under way, and it is at its start (no PR, no task branch),
    its draft PR is next to merge, or due, as takes_base judges."""
    root = feature.root
    if git("branch", "--show-current", cwd=root) != feature.branch or uncommitted_lines(root):
        return False
    if any(place.root and worktree.is_detached(place.root) for place in feature.tasks):
        return False
    if feature.pull is not None:
        return due or next_to_merge(feature, epics)
    return not git(
        "for-each-ref",
        "--format=%(refname)",
        f"refs/heads/task/{feature.branch}/",
        cwd=feature.primary,
    )


def repo_args(ws: layout.Workspace, feature: Feature, verb: str) -> list[str]:
    named = ["--repo", feature.repo] if len(ws.repos) > 1 else []
    return ["feature", verb, feature.branch, *named]


def merge_args(
    ws: layout.Workspace, feature: Feature, argument: str | None, clean: bool
) -> list[str]:
    named = ["--repo", feature.repo] if len(ws.repos) > 1 else []
    return [
        "feature",
        "merge",
        *(["--clean-only"] if clean else []),
        feature.branch,
        *([argument] if argument else []),
        *named,
    ]


def judged(
    ws: layout.Workspace,
    reading: Reading,
    feature: Feature,
    pull: provider.Details,
    unpassed: list[Unpassed],
) -> list[str]:
    """The gates that epc pr ready refuses pull on.
    unpassed gets the PR's head where its counted checks are pending or failed."""
    session = feature.session
    gates, checks, *_ = items.held(reading.issues(session, feature.own), pull, ws.root)
    if checks.counted and not checks.unread and checks.verdict in ("pending", "failed"):
        # The watch reads no workflow runs, which the full check has.
        read = functools.partial(session.checks, feature.own, pull, whole=True)
        unpassed.append((read, checks))
    return gates


def drafts(
    ws: layout.Workspace, reading: Reading, feature: Feature, unpassed: list[Unpassed]
) -> list[Step]:
    """The step returning a ready PR to draft, where epc pr ready would refuse the PR.
    unpassed: as for judged."""
    session = feature.session
    with unread(session.host):
        pull = session.details(feature.own, feature.opened_pull.number)
        # The user may have merged the PR since the plan listed it.
        reasons = judged(ws, reading, feature, pull, unpassed) if pull.state == "open" else []
    if not reasons:
        return []
    held = "; ".join(reasons).replace("`", "'")
    return [Step(DRAFT, pull.reference, held, ["pr", "draft", tracking.fix_item(ws, pull)])]


def unsent(
    ws: layout.Workspace, reading: Reading, feature: Feature, behind: bool = False
) -> list[Step]:
    """The step of a feature whose issue asks the user to send it upstream,
    where epc feature ready would refuse the feature, its upstream PR has its files
    or origin's commit is another; none where that PR went unread, so that the item stays.
    behind: upstream went unread, so none where the primary holds no copy to judge by."""
    session, issue = feature.session, feature.issue
    assert issue is not None
    asked = send.asked(issue)
    with unread(session.host):
        try:
            found = change(ws, feature.repo, issue)
            if found.sha != asked:
                held = found.sha[:12] or "nothing"
                reasons = [f"asks to send {str(asked)[:12]}, and origin has {held}"]
            else:
                issues = reading.issues(session, feature.own)
                read, sent = tracking.read_sent(session, ws, feature.repo, issue)
                if not read:
                    return []
                reasons, _ = send.gates(issues, ws, feature.repo, issue, found, sent)
        except Unread:
            raise
        except Failure as error:
            if behind and not isinstance(error, tracking.BASE_FAULTS):
                return []
            reasons = [str(error)]
    if not reasons:
        return []
    held = "; ".join(reasons).replace("`", "'")
    return [Step(DRAFT, issue.reference, held, repo_args(ws, feature, "ready"))]


def broken(
    ws: layout.Workspace,
    reading: Reading,
    unpassed_branches: list[Unpassed],
) -> list[Step]:
    """A step for each repo of the workspace whose default branch's head failed a check.
    A repo whose checks the token may not read is left out.
    unpassed_branches gets each head with pending or failed checks."""
    out = []
    for host in provider.PROVIDERS:
        for repo in dict.fromkeys(epic.workspace_repos(ws.root, host)):
            session = reading.session(host)
            with unread(host):
                branch = session.default_branch(repo)
                try:
                    found = session.branch_checks(repo, branch) if branch else None
                except provider.HostError as error:
                    if error.status != 403:
                        raise
                    continue
            if found is None or found.verdict == "passed":
                continue
            unpassed_branches.append(
                (functools.partial(session.branch_checks, repo, branch), found)
            )
            failed = [run for run in found.runs if run.result in provider.FAILED]
            # A cancelled run is no fault of the branch: a later run of its workflow cancels one.
            failed = [run for run in failed if run.result != "cancelled"]
            if found.verdict == "failed" and failed:
                held = f"checks failed on {branch} at {found.head[:12]}: {provider.listed(failed)}"
                out.append(Step(STANDING, repo, held, [], True))
    return out


def unissued(reading: Reading, feature: Feature) -> Step:
    """The orchestrator's step for a feature without its one issue."""
    pull = feature.pull
    name = pull.reference if pull else feature.branch
    if feature.doubled:
        return Step(STANDING, name, str(feature.doubled), [], True)
    with unread(feature.session.host):
        issues = reading.issues(feature.session, feature.own)
        why = tracking.no_feature(issues, feature.opened_pull, "")
    return Step(STANDING, name, why, [], True)


def untitled(reading: Reading, feature: Feature) -> Step | None:
    """The orchestrator's step for a feature with tasks under way and no PR,
    whose open issue is no longer titled for its branch."""
    under = any(place.task != worktree.MERGE_TASK for place in feature.tasks)
    if feature.issue or feature.pull or feature.doubled or feature.moved or not under:
        return None
    session = feature.session
    with unread(session.host, reading.command):
        issues = reading.issues(session, feature.own)
        found = tracking.work_issues(issues, feature.own, feature.branch, None)
        if not found or found[0].state != "open" or tracking.other_owner(session, found[0].body):
            return None
    # The list of open issues, which feature.issue comes from, may lag behind.
    if tracking.title_branch(found[0].title) == feature.branch:
        return None
    fix = tracking.retitle_command(found[0], feature.branch)
    why = f"has no open feature issue; run `{fix}`"
    return Step(STANDING, feature.branch, why, [], True)


def waits(
    ws: layout.Workspace,
    reading: Reading,
    feature: Feature,
    issue: provider.Details,
    unpassed: list[Unpassed],
) -> list[Step]:
    """The step of a draft PR whose waiting line, on issue, asks for the mark,
    judged on what holds now; none while it holds another open PR.
    The orchestrator takes one whose gate refuses, whose named PR closed unmerged
    or whose waiting line names a number that is not in the repo.
    unpassed: as for judged.
    Needs origin's commits in the primary and a current recorded base."""
    session, own = feature.session, feature.own
    with unread(session.host):
        pull = session.details(own, feature.opened_pull.number)
        closed, missing = [], []
        for number in items.awaited(issue.body):
            why = f"{own} has no #{number}"
            try:
                found = session.item(own, number)
            except provider.HostError as error:
                if error.status != provider.TRANSFERRED:
                    raise
                found, why = None, str(error)
            if found is None:
                missing.append(
                    f"{issue.reference} says `{items.WAITS.format(number)[2:]}`, and {why}; "
                    f"correct the line with `epc issue edit {issue.reference}`"
                )
            elif found.state == "closed":
                closed.append(f"{found.reference} closed unmerged")
        if missing:
            return [Step(MARK, pull.reference, "; ".join(missing), [], True)]
        reasons = closed + judged(ws, reading, feature, pull, unpassed)
        if not reasons and items.holders(session, pull, ws.root):
            return []
        # A base whose PR merged needs a retarget, and pr draft would drop the waiting line.
        unopened = (
            pull.base != session.default_branch(own) and items.base_pull(session, pull) is None
        )
    item = tracking.fix_item(ws, pull)
    if reasons:
        held = "; ".join(reasons).replace("`", "'")
        args = ["pr", "view" if closed or unopened else "draft", item]
        return [Step(MARK, pull.reference, held, args, True)]
    return [Step(MARK, pull.reference, "it no longer waits for another PR", ["pr", "ready", item])]


def merges(
    ws: layout.Workspace,
    feature: Feature,
    epics: list[Epic],
    ready: list[provider.Details],
    left: Container[str] = (),
    due: bool = False,
) -> list[Step]:
    """The merge steps of a feature whose PR is a draft or which has none,
    or the step saying why it is finished.
    due: as for takes_clean."""
    if feature.merging():
        if merge_running(ws, feature.branch):
            return []
        # The folders were listed earlier: the merge may have ended since.
        if not (layout.task_home(ws, feature.branch) / worktree.MERGE_TASK).is_dir():
            return []
        started = merge_started(ws, feature.branch)
        return [
            Step(
                CONTINUE,
                feature.branch,
                "a merge is under way" if started else "a merge stopped during its setup",
                ["feature", "merge", "--continue" if started else "--abort", feature.branch],
                True,
            )
        ]
    local = f"refs/heads/{feature.branch}"
    with unread(feature.session.host):
        why = history.finished(ws, feature.repo, feature.branch, local)
    if why:
        return [Step(STANDING, feature.branch, why, [], True)]
    found = moves(ws, feature, ready, left)
    # A conflict with the base comes first; ready PRs are judged after its merge.
    found = [move for move in found if move.argument is None and move.paths] or found
    out = [
        Step(
            CONFLICT,
            feature.branch,
            f"conflicts with {move.name} in {', '.join(move.paths)}",
            merge_args(ws, feature, move.argument, False),
            True,
        )
        for move in found
        if move.paths
    ]
    # Only the base's commits move clean; a ready PR's head moves where it conflicts,
    # and so does the base of a feature that goes upstream.
    clean = [] if out or feature.upstream else [move for move in found if move.argument is None]
    if clean and takes_clean(feature, epics, due):
        out += [
            Step(
                CLEAN,
                feature.branch,
                f"{move.name} has {move.tip[:12]}, which {feature.branch} does not, and "
                "merges cleanly",
                merge_args(ws, feature, None, True),
            )
            for move in clean
        ]
    return out


def left_behind(feature: Feature, kept: work.Kept, command: str = "epc next") -> work.Left:
    """(branch, task or repo) -> the merged_text of what kept holds of feature and its tasks,
    where the PR of feature merged; empty where another orchestrator owns the feature,
    and where the merge holds all of it.
    Asks the host only for a kept feature without an open PR.
    kept: work.Work's. command: the rerun an unread host's message names."""
    session, issue, out = feature.session, feature.issue, {}
    if feature.pull is not None or feature.moved or feature.branch not in kept:
        return out
    with unread(session.host, command):
        issues = tracking.Issues(session, [feature.own])
        pull, issue = tracking.merged_work(issues, issue, feature.own, feature.branch)
        if pull is None:
            return out
        owned = tracking.owned_body(session, issue or pull) is None
    for name, error in kept[feature.branch]:
        task = layout.task(name)
        if (task.repo if task else name) == feature.repo and not out.get((feature.branch, name)):
            named = owned and (task or isinstance(error, worktree.Kept))
            args = feature.ws, feature.repo, pull, task, f"`{command}`", issue is not None
            text, more = worktree.merged_text(*args) if named else ("", False)
            out[feature.branch, name] = text if more else ""
    return out


def startable(
    ws: layout.Workspace, reading: Reading, epics: list[Epic], ended: Container[tuple[str, int]]
) -> tuple[list[tuple[layout.Task, str]], list[Step]]:
    """((task, the words naming its epic) of the first task that can start of each feature,
    a step for each task whose wait never ends as planned).
    The features are those of each epic, in order, then the open ones outside all of them.
    A task that can start, or never will, is Planned, and its feature is no other orchestrator's,
    has no ready PR, no unread upstream PR and no unchecked item on its issue,
    which is not in ended.
    An unread wait raises Unread."""
    first, stuck = [], []
    # (repo, issue number) -> what read_wait reads of it, from what is read already
    read = {}
    for held in epics:
        for issue in (held.issue, *held.subs):
            repo = worktree.origin_repo(ws, issue.repo)
            if repo is not None:
                read[repo, issue.number] = held.session, issue
    for key, issues in reading.cache.items():
        if key[0] == "issues":
            for issue in itertools.chain.from_iterable(issues.listed.values()):
                repo = worktree.origin_repo(ws, issue.repo)
                if repo is not None:
                    read[repo, issue.number] = issues.session, issue
    # (session, feature issue, the words that name its epic)
    features = [
        (held.session, sub, f"epic {tracking.short(held.issue.repo, held.issue.number, sub.repo)}")
        for held in epics
        for sub in held.subs
    ]
    placed = {sub.key for held in epics for sub in held.subs}
    for host in provider.PROVIDERS:
        for own in dict.fromkeys(epic.workspace_repos(ws.root, host)):
            session = reading.session(host)
            for issue in sorted(reading.open_features(session, own), key=lambda i: i.number):
                if issue.key not in placed:
                    features.append((session, issue, "no epic"))
    for session, issue, words in features:
        repo = worktree.origin_repo(ws, issue.repo)
        if (
            issue.state != "open"
            or repo is None
            or issue.key in ended
            or epic.feature_head(session, issue) is None
            or body.pending(issue.body)
            or tracking.other_owner(session, issue.body) is not None
        ):
            continue
        planned = [
            task
            for task, (_, line) in tracking.task_lines(body.lines_of(issue.body)[0], repo).items()
            if task.number == issue.number and line.rank == fields.PLANNED and not line.blocked
        ]
        if not planned or any(
            pull.state == READY
            for pull in epic.claims(session, issue, reading.pulls(session, issue.repo))
        ):
            continue
        may_start = tracking.read_sent(session, ws, repo, issue)[0]
        for task in planned:
            try:
                if not tasks.judge_waits(ws, task, issue, read)[1] and may_start:
                    first.append((task, words))
                    may_start = False
            except tasks.WaitError as error:
                if error.unread:
                    raise Unread(error.why, error.error, "epc next") from None
                stuck.append(Step(STANDING, str(task), f"{error.reason}; {error.fix}", [], True))
    return first, stuck


def unplanned(reading: Reading) -> str | None:
    """The line on the open issues of the workspace's repos that nobody planned;
    None where there is none.
    Such an issue is no feature and has no sub-issue.
    One by a core author also has no unchecked item and waits for no merge."""
    found = []
    for host in provider.PROVIDERS:
        for own in dict.fromkeys(epic.workspace_repos(reading.ws.root, host)):
            session = reading.session(host)
            opened = reading.opened(session, own)
            with unread(host, reading.command):
                features = {issue.key for issue in reading.open_features(session, own)}
                found += [
                    issue
                    for issue in opened
                    if issue.key not in features
                    and not issue.subs
                    and not (held_back(issue.body) and session.trusted(issue.repo, issue.author))
                ]
    if not found:
        return None
    found.sort(key=lambda issue: (issue.created, issue.number))
    named = []
    for issue in found[-10:]:
        repo = worktree.origin_repo(reading.ws, issue.repo) if len(reading.ws.repos) > 1 else ""
        named.append(f"{repo}#{issue.number}")
    older = f" and {len(found) - 10} older" if len(found) > 10 else ""
    are = "is" if len(found) == 1 else "are"
    return f"{items.plural(len(found), 'open issue')} {are} not planned: {', '.join(named)}{older}"


def held_back(text: str) -> bool:
    """Whether the text of an issue says what it waits for:
    an unchecked item, or a line on a merge."""
    lines = body.lines_of(text)[0]
    return bool(body.pending(text)) or any(
        fields.AFTER_MERGE.match(lines[index]) for index in body.unfenced(lines)
    )


def due(
    ws: layout.Workspace,
    unpassed_branches: list[Unpassed] | None = None,
    plan_times: list[str] | None = None,
    reading: Reading | None = None,
) -> list[Step]:
    """The Steps the workspace's state calls for, in the order of their kinds.
    Reads the host and origin, fetching the PR heads a grafted parent needs;
    a host or an origin left unread raises Failure.
    unpassed_branches is that of broken, drafts and waits.
    plan_times gets the host's times at which to plan again though nothing changed:
    the quiet_times of notes, and when to read again an upstream PR that went unread.
    reading: one of ws for the caller to use again.
    One plan holds together: it names no merge of the head of a ready PR it names a draft for,
    no clean move of a feature it names a conflict for, and no clean move where it names a draft."""
    provider.MERGED.clear()
    tracking.SENT.clear()
    tracking.UNREAD.clear()
    tracking.REPORTED.append(True)
    reading = reading or Reading(ws)
    times = [] if plan_times is None else plan_times
    try:
        found = plan(reading, [] if unpassed_branches is None else unpassed_branches, times)
    except provider.HostError as error:
        raise Unread(f"cannot read the host: {error}", error, "epc next") from None
    finally:
        tracking.REPORTED.pop()
    for line, error, at in tracking.UNREAD.values():
        reading.behind.append(line)
        if isinstance(error, provider.HostError) and at is not None:
            wait = error.wait or (REFUSED_WAIT if error.standing else 0)
            times.append(shifted(at, math.ceil(wait)))
    return found


def plan(
    reading: Reading,
    unpassed_branches: list[Unpassed],
    plan_times: list[str],
) -> list[Step]:
    # A plain Failure: a rerun meets the same refusal.
    if refused := refused_repo(reading):
        raise refused
    ws, features = reading.ws, reading.features
    epics = reading.epics()
    owned = [feature for feature in features if feature.owned]
    # The ready PRs a feature can conflict with; one based on its branch holds its commits.
    ready = {
        (feature.repo, feature.branch): []
        if feature.ready()
        else [
            pull
            for pull in reading.pulls(feature.session, feature.own)
            if pull.state == READY and pull.base != feature.branch
        ]
        for feature in owned
    }
    heads = [
        (feature.repo, pull.head)
        for feature in owned
        for pull in ready[feature.repo, feature.branch]
    ]
    heads += [(feature.repo, feature.pull.base) for feature in owned if feature.pull is not None]
    waiting = [
        (feature, feature.issue)
        for feature in owned
        if feature.pull is not None
        and feature.issue is not None
        and not feature.ready()
        and items.waits(feature.issue.body)
    ]
    heads += [(feature.repo, feature.branch) for feature in owned if feature.ready()]
    heads += [
        (feature.repo, tracking.sent_branch(feature.branch))
        for feature in owned
        if feature.to_send()
    ]
    heads += [
        (feature.repo, pull.head)
        for feature, _ in waiting
        for pull in reading.pulls(feature.session, feature.own)
    ]
    opened = {(feature.repo, feature.branch) for feature in features if feature.pull}
    todo = work.work(ws, heads, opened=opened)
    if todo.unread:
        repo, why = next(iter(todo.unread.items()))
        raise Unread(f"cannot read {repo}: {why}", rerun="epc next")
    reading.behind = [
        f"{repo}: cannot read upstream: {why}; the steps use the copy last fetched"
        for repo, why in todo.behind.items()
    ]
    steps = []
    held = [(repo, why) for repo, why in todo.fetch.items()]
    held += [
        (repo, f"its primary fast-forwards to {upstream}")
        for repo, upstream in todo.forward.items()
    ]
    held += [(branch, "its merged folder is still there") for branch in todo.remove()]
    rebased = {feature: why for feature in features if (why := feature.base_due(reading))}
    held += [(feature.opened_pull.reference, why) for feature, why in rebased.items()]
    held += reading.misassigned()
    if held:
        held.sort(key=lambda entry: entry[0])
        steps.append(
            Step(
                SYNC,
                ", ".join(dict.fromkeys(name for name, _ in held)),
                "; ".join(why for _, why in held),
                ["sync"],
            )
        )
    merged = set()
    for feature in features:
        for (branch, name), why in left_behind(feature, todo.kept).items():
            if why:
                merged.add(feature)
                steps.append(Step(STANDING, layout.task(name) or branch, why, [], True))
    steps += broken(ws, reading, unpassed_branches)
    noted, ended = notes(ws, reading, epics, plan_times)
    steps += noted
    # The gates of a PR whose head the primary lacks, or whose base epc sync sets, wait for it.
    named = set()
    for feature in owned:
        found = []
        if feature.to_send():
            found = unsent(ws, reading, feature, feature.repo in todo.behind)
        elif (
            feature.ready()
            and feature not in rebased
            and has_commit(feature.primary, feature.opened_pull.sha)
        ):
            found = drafts(ws, reading, feature, unpassed_branches)
        steps += found
        if found:
            named.add((feature.repo, feature.branch))
    steps += [
        unissued(reading, feature)
        for feature in owned
        if not feature.ready() and feature.issue is None and (feature.pull or feature.doubled)
    ]
    steps += filter(None, (untitled(reading, feature) for feature in features))
    # A waiting PR with no refusal takes no clean move, which would change the checked head,
    # save the one that takes a grafted parent's commits from its base.
    kept, behind = set(), set()
    for feature, issue in waiting:
        current = feature.repo not in todo.fetch and feature not in rebased
        if current and takes_base(ws, feature):
            behind.add((feature.repo, feature.branch))
            continue
        found = waits(ws, reading, feature, issue, unpassed_branches) if current else []
        steps += found
        if not any(step.for_orchestrator for step in found):
            kept.add((feature.repo, feature.branch))
    for feature in owned:
        if not feature.ready() and not feature.doubled and feature not in merged:
            key = feature.repo, feature.branch
            left = {branch for repo, branch in named if repo == feature.repo}
            found = merges(ws, feature, epics, ready[key], left, key in behind)
            if key in kept:
                found = [step for step in found if step.kind != CLEAN]
            steps += found
    if any(step.kind == DRAFT for step in steps):
        steps = [step for step in steps if step.kind != CLEAN]
    first, stuck = startable(ws, reading, epics, ended)
    steps += stuck
    steps += [Step(START, str(task), f"can start ({words})", [], True) for task, words in first]
    steps += [Step(NOTE, found.branch, found.moved, [], True) for found in features if found.moved]
    return sorted(steps, key=lambda step: step.kind)


def review_words(rounds: list[list[dict[str, Any]]], commits: int | None) -> list[str]:
    """The state of a review: its last round, the defects that round left, the commits since it.
    rounds: those of each of its records, of which two machines can post one each."""
    if len(rounds) > 1:
        return [f"{len(rounds)} records of rounds"]
    named, left = f"round {len(rounds[0])}", review.defects_left(rounds[0])
    return [
        *([named, review.left_words(left)] if left else [f"{named} left no defect"]),
        *([f"{items.plural(commits, 'commit')} since"] if commits is not None else []),
    ]


def task_words(
    feature: Feature,
    task: layout.Task,
    rounds: list[list[dict[str, Any]]],
    read: str | None,
) -> list[str]:
    """The state of a task in progress; rounds as for review_words, read as for work.commits_of."""
    place = layout.path(feature.ws, feature.repo, feature.branch, task)
    try:
        commits, changed = work.task_work(feature.primary, place, feature.branch, task, read)
        tree = ["uncommitted changes"] if changed else []
    except Failure:
        commits, tree = None, ["cannot read the worktree"]
    if not (place / ".git").exists():
        tree = ["no worktree here"]
        # A finish removes the task's branch, also where the write of its line fails or waits.
        if not has_ref(feature.primary, f"refs/heads/{task_branch(feature.branch, task)}"):
            commit = worktree.task_commit(feature.ws, feature.repo, feature.branch, task)
            tree = [f"committed as {commit[:12]}, its line not written"] if commit else tree
    if rounds:
        return [*review_words(rounds, commits), *tree]
    counted = [items.plural(commits, "commit")] if commits is not None else []
    return ["in progress", *counted, *tree, "no review"]


def sent_words(feature: Feature, issue: provider.Details) -> str:
    """Where feature, which goes upstream and has no item Send, stands there."""
    read, pull = tracking.read_sent(feature.session, feature.ws, feature.repo, issue)
    if pull is None:
        return "goes upstream" if read else "cannot read its upstream PR"
    held = send.holds_files(feature.primary, pull, f"refs/heads/{feature.branch}")
    if pull.state in tracking.OPEN and not held:
        return f"rework to send to {pull.reference}"
    return (
        f"sent as {pull.reference}, {'closed unmerged' if pull.state == 'closed' else pull.state}"
    )


def task_fix(
    feature: Feature, issue: provider.Details, comments: list[dict[str, Any]]
) -> str | None:
    """What epc pr ready holds a feature of one task for, without a feature review round;
    None where it holds nothing, and for several tasks."""
    gated = review.Review(feature.session, issue, "feature", issue.reference, comments=comments)
    try:
        lines = review.patch_gaps(
            feature.ws,
            gated,
            feature.repo,
            feature.branch,
            feature.pull,
            issue.reference,
            host=False,
        )
    except Failure as error:
        return str(error)
    return "; ".join(lines) if lines else None


def feature_line(feature: Feature, issue: provider.Details) -> str | None:
    """What stands of feature, whose issue is issue: facts, and of the host's text
    only the names of the failed checks of the draft PR of a finished feature.
    None for a ready PR, or a feature the user can send, without an open task.
    Else reads the issue's comments, once."""
    tasks = tracking.task_lines(body.lines_of(issue.body)[0], feature.repo)
    ranks = [line.rank for _, line in tasks.values()]
    opened = fields.PLANNED in ranks or fields.STARTED in ranks
    if feature.ready() and not opened:
        return None
    comments = review.comments_of(feature.session, issue)

    def recorded(key: str) -> tuple[list[list[dict[str, Any]]], str | None]:
        """(the rounds of each record of the review key, the commit its last round read);
        "" for a round that read none in this repo."""
        held = review.Review(feature.session, issue, key, "", comments=comments)
        rounds = [record.rounds for record in review.held_records(held) if record.rounds]
        read = review.last_heads(rounds[-1]).get(feature.own.lower(), "") if rounds else None
        return rounds, read

    states = []
    for task, (_, line) in tasks.items():
        if line.blocked:
            ref = quiet.blocker(issue, line)
            by = f" by {short(*ref, issue.repo)}" if ref else ""
            states.append(f"{task.name} blocked{by}")
        elif line.rank == fields.STARTED:
            words = task_words(feature, task, *recorded(task.name))
            states.append(f"{task.name} {', '.join(words)}")
    for rank, noun in ((fields.PLANNED, "planned"), (fields.DONE, "finished")):
        if rank in ranks:
            states.append(f"{ranks.count(rank)} {noun}")
    rounds, read = recorded("feature")
    if rounds:
        commits = work.commits_of(feature.primary, feature.branch, read=read)
        states.append(f"feature review {', '.join(review_words(rounds, commits))}")
    elif not opened:
        states.append(task_fix(feature, issue, comments) or "no feature review")
    if feature.pull:
        ready = feature.pull.state == READY
        failed = "" if ready or opened else failed_checks(feature, feature.pull)
        states.append(f"{'ready' if ready else 'draft'} PR #{feature.pull.number}{failed}")
    elif feature.upstream:
        states.append("ready to send" if feature.ready() else sent_words(feature, issue))
    else:
        states.append("no PR")
    return f"{feature.branch} ({feature.repo}#{issue.number}): {'; '.join(states)}"


def failed_checks(feature: Feature, pull: provider.Details) -> str:
    """What a feature_line adds for the failed checks of pull; empty where none failed."""
    checks = review.draft_checks(feature.session, pull, feature.ws.root)
    if checks is None or checks.verdict != "failed":
        return ""
    failed = [run for run in checks.runs if run.result in provider.FAILED]
    return f", checks failed: {provider.listed(failed)}"


def in_progress(reading: Reading) -> list[str]:
    """The feature_line of each feature of this workspace with an open issue,
    or the record of its review that this epc does not know.
    A host left unread raises Unread."""
    out = []
    for feature in reading.features:
        if feature.issue is not None and feature.owned:
            with unread(feature.session.host, reading.command):
                try:
                    line = feature_line(feature, feature.issue)
                except review.Unknown as error:
                    line = f"{feature.branch} ({feature.repo}#{feature.issue.number}): {error}"
                out.append(line)
    return [line for line in out if line]


def main(cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    show(root, out)
    return 0


def show(root: Path, out: TextIO) -> list[Step]:
    """Prints what `epc next` prints in the workspace at root; returns the plan it printed."""
    # autopilot imports this module.
    from . import autopilot

    ws = config.load_workspace(root)
    reading = Reading(ws)
    found = due(ws, reading=reading)
    printed = [*reading.behind, *(step.line() for step in found)]
    # The steps of the tasks that can start are the last ones.
    more = sum(step.kind == START for step in found) - 10
    if more > 0:
        printed[-more:] = [f"{items.plural(more, 'more feature')} can start"]
    for line in printed:
        print(line, file=out)
    lines = in_progress(reading)
    if lines:
        print(IN_PROGRESS, *lines, sep="\n", file=out)
    issues = unplanned(reading)
    if issues:
        print(issues, file=out)
    hosted = any(epic.workspace_repos(root, host) for host in provider.PROVIDERS)
    if hosted and not autopilot.running(root):
        print(NO_AUTOPILOT, file=out)
    return found
