"""Waits for a change on the PRs and issues of the code host, printing a line per change."""

from __future__ import annotations

import collections
import contextlib
import datetime
import functools
import math
import sys
import time
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from typing import TextIO
from typing import TypeVar
from typing import cast

from epicycle import body
from epicycle import config
from epicycle import epic
from epicycle import items
from epicycle import layout
from epicycle import orchestrator
from epicycle import provider
from epicycle import style
from epicycle import tracking
from epicycle import turn
from epicycle.git import Failure as WorkspaceRefusal

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Mapping


T = TypeVar("T")
# Seconds between two reads of the host.
INTERVAL = 30
# Seconds the window ends before the host's time:
# the host may list a change this long after its date, and it is still reported, once.
LOOKBACK = 15
# Whose an item is (Watch.whose).
MINE, BASE, OTHER, NOBODY = "mine", "base", "other", "nobody"
# An issue event -> the state change it makes.
STATE_EVENTS = {
    "closed": "closed",
    "reopened": "reopened",
    "merged": "merged",
    "ready_for_review": "ready",
    "convert_to_draft": "draft",
}


class Failure(Exception):
    """A refusal or host failure; the command exits 1."""


def stamp(text: str) -> str:
    """A time without an offset reads as UTC."""
    moment = datetime.datetime.fromisoformat(text.strip().replace("z", "Z"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).strftime(provider.STAMP)


def shifted(moment: str, seconds: int) -> str:
    return (
        datetime.datetime.strptime(moment, provider.STAMP) + datetime.timedelta(seconds=seconds)
    ).strftime(provider.STAMP)


def transition(before: str, after: str) -> str:
    if after in ("merged", "closed"):
        return after
    if before in ("merged", "closed"):
        return "reopened"
    return "ready" if after == "open" else "draft"


def event_change(event: provider.Event, assignees: str) -> str | None:
    if event.kind in STATE_EVENTS:
        return STATE_EVENTS[event.kind]
    if event.kind in ("assigned", "unassigned"):
        return assignees
    if event.kind == "renamed" and event.rename:
        was, now = (title.startswith(provider.DRAFT_PREFIX) for title in event.rename)
        if was != now:
            return "draft" if now else "ready"
    return None


def is_bot(login: str | None) -> bool:
    return login is not None and login.lower().endswith("[bot]")


def body_at(current: str, edits: list[provider.Edit] | None, time: str) -> str:
    """The body at time, from edits (oldest first): the earliest edit's body
    where time precedes every edit; current without edits, or where edits is None."""
    before = [edit for edit in edits or () if edit.time < time]
    return (before[-1] if before else edits[0]).body if edits else current


def box_key(text: str) -> str:
    return body.name_of(text) or text


def newly_checked(then: str, now: str) -> list[str]:
    held = {box_key(text) for text in body.boxes(then)[1]}
    return sorted(text for text in body.boxes(now)[1] if box_key(text) not in held)


def only_checks(then: str, now: str) -> bool:
    """Whether now is then with at most boxes under Needs attention checked."""
    before, after = (body.lines_of(body.normalised(text))[0] for text in (then, now))
    unchecked = {at: text for at, checked, text in body.needs(before) or () if not checked}
    checked = {at: text for at, checked, text in body.needs(after) or () if checked}
    return len(before) == len(after) and all(
        was == line or at in unchecked and unchecked[at] == checked.get(at)
        for at, (was, line) in enumerate(zip(before, after))
    )


def adders(
    edits: list[provider.Edit], upper: str, read: Callable[[str], set[str]]
) -> dict[str, tuple[str, str]]:
    """Each entry read finds in a body -> (editor, time) of the last edit before upper
    that added it.
    edits are oldest first."""
    out, held = {}, set()
    for edit in edits:
        if edit.time >= upper:
            break
        found = read(edit.body)
        out.update((entry, (edit.editor, edit.time)) for entry in found - held)
        held = found
    return out


class Listed:
    def __init__(self, session: provider.Session, repo: str) -> None:
        self.session, self.repo = session, repo

    def __getattr__(self, name: str) -> object:
        return getattr(self.session, name)

    @functools.cached_property
    def opened(self) -> dict[int, provider.Details]:
        return {issue.number: issue for issue in self.session.open_issues(self.repo)}

    def open_issues(self, repo: str) -> list[provider.Details]:
        return (
            list(self.opened.values())
            if repo.lower() == self.repo.lower()
            else self.session.open_issues(repo)
        )

    def details(self, repo: str, number: int) -> provider.Details:
        if repo.lower() == self.repo.lower() and number in self.opened:
            return self.opened[number]
        return self.session.details(repo, number)


@dataclass
class Target:
    repo: str  # owner/repo
    # number -> Details at the start;
    # a compared item's state and assignees come from the last lists.
    start: dict[int, provider.Details] = field(default_factory=dict)
    advanced: dict[int, str] = field(
        default_factory=dict
    )  # number -> the window's end at the lists its start state came from
    latest: dict[int, provider.Details] = field(
        default_factory=dict
    )  # number -> Details of each open PR, as last read
    checks: dict[int, provider.Checks] = field(
        default_factory=dict
    )  # number -> Checks of each open PR, as last read
    awaiting: set[int] = field(
        default_factory=set
    )  # numbers of PRs whose kept verdict the host judges anew
    # number -> the item's body at the last lists, for a proxy that hides the edit history
    bodies: dict[int, str] = field(default_factory=dict)
    # The host's time once the start state is read. The state holds each change up to then,
    # so until the window passes it a start item's events are read too.
    read: str = ""


@dataclass
class Upstream:
    """The PRs that send the workspace's features to one upstream.
    A read reports what the host dates from bound on, and only a complete one moves bound:
    whatever fails stays due, and no other repo waits for it."""

    repo: str  # owner/repo
    # The repos whose features go there: the workspace's name -> owner/repo.
    forks: dict[str, str] = field(default_factory=dict)
    bound: str = ""  # each change dated before it is reported
    resume: str = ""  # the host's time before which it is not read again
    refused: bool = False  # whether the last read's refusal is HostError.paced
    pulls: list[provider.Details] = field(default_factory=list)  # as last found
    # (number, head commit) of each open PR -> the verdict of its checks, as last read;
    # pending too where they finished at or after bound
    verdicts: dict[tuple[int, str], str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)  # those no poll has returned yet


class Watch:
    """The watch of targets, and of upstreams, through one Session.

    given   --since, or None
    cwd     where commands named in lines run
    began   the host's time at its first answer
    since   given, else began: changes are dated from then on
    window  LOOKBACK before the host's time at the last lists, never before since:
            each change dated before it is examined, and the next lists start from it
    """

    def __init__(self, session: provider.Session, given: str | None, cwd: str | Path = ".") -> None:
        self.session, self.given, self.cwd, self.targets = session, given, cwd, []
        # The workspace's name in an Owner line; read per lists, as a claim may make it meanwhile.
        self.name: str | None = None
        self.began: str | None = None
        self.since: str | None = None
        self.window: str | None = None
        # Whether the last poll read a change of a target's item that no lists held before.
        self.changed = False
        self.seen = set()  # (owner/repo, number, stamp) of each item the last lists held
        self.bases = {}  # owner/repo, lowered -> based(owner/repo)
        self.lists = {}  # owner/repo, lowered -> listing(owner/repo); per lists
        self.feature_issues = {}  # PR key -> Details of its feature issue, None for none; per lists
        self.histories = {}  # issue key -> history(issue); per lists
        self.upstreams: list[Upstream] = []
        # (what went unread, the failure) of each failed read of an upstream yet to be noted.
        self.unread: list[tuple[str, provider.HostError]] = []
        self.pushers = {}  # (owner/repo lowered, sha) -> login of the commit's author, None where unlinked

    @functools.cached_property
    def ws(self) -> layout.Workspace:
        root = layout.find_workspace(Path(self.cwd))
        assert root is not None  # only a workspace lists an upstream
        return config.load_workspace(root)

    def goes_upstream(self, details: provider.Details) -> bool:
        """Whether an Upstream, read or not, and no Target reports details:
        a PR there from a send branch of one of its forks."""
        return details.head.startswith(tracking.sent_branch("")) and any(
            details.repo.lower() == upstream.repo.lower()
            and details.head_repo.lower() in map(str.lower, upstream.forks.values())
            for upstream in self.upstreams
        )

    def read_upstreams(self, window: str) -> None:
        """Reads each upstream that is due, up to window, the end of the window of the targets;
        a failure leaves the upstream as it was."""
        for upstream in self.upstreams:
            now = self.host_time(self.session.now)
            if now < upstream.resume:
                continue
            upper = max(upstream.bound, window)
            try:
                upstream.pulls = self.sent(upstream)
                verdicts, lines = {}, []
                for pull in upstream.pulls:
                    whats = self.sent_changes(upstream, pull, upper)
                    whats += self.sent_checks(upstream, pull, upper, verdicts)
                    lines += [f"{pull.reference} pr (upstream) {pull.state}: {w}" for w in whats]
            except provider.HostError as error:
                self.unread.append(
                    (f"cannot read {upstream.repo} since {upstream.bound}: {error}", error)
                )
                upstream.resume = shifted(now, math.ceil(error.wait))
                upstream.refused = error.paced
                continue
            upstream.bound, upstream.verdicts, upstream.refused = upper, verdicts, False
            upstream.lines += lines

    def sent(self, upstream: Upstream) -> list[provider.Details]:
        """The PRs in upstream of the workspace's feature worktrees."""
        found = {}
        for place in layout.checkouts(self.ws):
            # A place that names another repo of the workspace has no folder.
            if place.kind != "feature" or place.folder is None or place.repo not in upstream.forks:
                continue
            assert place.repo is not None
            own = upstream.forks[place.repo]
            listed = cast("provider.Session", self.listing(own))
            with contextlib.suppress(tracking.Doubled):
                issue = tracking.Issues(listed, [own]).feature(place.folder, own)
                pull = issue and tracking.sent_pull(self.session, self.ws, place.repo, issue)
                if pull:
                    found[pull.number] = pull
        return list(found.values())

    def sent_changes(self, upstream: Upstream, pull: provider.Details, upper: str) -> list[str]:
        """The opening of pull, each change of its state,
        and each comment and review by the user or a maintainer, dated from bound to upper,
        an approval without text left out."""
        lower = upstream.bound
        if pull.updated < lower:
            return []
        whats = []
        if lower <= pull.created < upper:
            whats.append(f"opened by {self.named(pull, pull.author, pull.association)}")
        for what, actor, _ in self.made(pull, lower, upper):
            if what.startswith("assignees") or self.own(actor):
                continue
            if what == "closed" and pull.state == "merged":
                continue
            if self.trusted(pull, actor):
                whats.append(what)
            elif is_bot(actor) or actor.lower() == pull.author.lower():
                whats.append(f"{what} by {self.named(pull, actor, pull.association)}")
            else:
                # The host lets only the author and maintainers change a PR.
                whats.append(f"{what} by {items.labelled(actor, provider.TEAM)}")
        for part in self.session.parts(pull, lower):
            level = self.session.trust_level(pull.repo, part.author, part.association)
            if (
                part.time < upper
                and level != provider.COMMUNITY
                and not self.own(part.author)
                and not self.bare_approval(pull, part)
            ):
                whats.append(f"{part.kind} by {items.labelled(part.author, level)}")
        return list(dict.fromkeys(whats))

    def bare_approval(self, pull: provider.Details, part: provider.Part) -> bool:
        """Whether part approves pull without a word: no text and no inline comment.
        Reads the review's own comments, as the host dates each by when it was drafted,
        which can be before any window that holds the review."""
        if part.kind != "review" or part.note != "approved" or part.body.strip():
            return False
        url = self.session.host.inline_comments_url(pull.repo, pull.number, part.review)
        return not self.session.get(url)[0]

    def sent_checks(
        self,
        upstream: Upstream,
        pull: provider.Details,
        upper: str,
        verdicts: dict[tuple[int, str], str],
    ) -> list[str]:
        """The checks of an open pull that failed since the last read; fills verdicts.
        Checks that passed are read again, since one can still fail on the same head.
        A conflict brings no line: epc next names the merge that ends it."""
        if pull.state not in ("open", "draft"):
            return []
        head = pull.number, pull.sha
        before = upstream.verdicts.get(head)
        if before in ("failed", "conflicting") and pull.updated < upstream.bound:
            verdicts[head] = before
            return []
        checks = self.session.checks(pull.repo, pull)
        verdicts[head] = checks.verdict if checks.finished < upper else "pending"
        if (
            verdicts[head] != "failed"
            or before not in ("pending", "passed")
            and checks.finished < upstream.bound
        ):
            return []
        return [f"checks failed ({checks.described()})"]

    def returned(self, lines: list[str]) -> list[str]:
        """lines, then those the upstreams hold, which hold them no longer."""
        for upstream in self.upstreams:
            lines += upstream.lines
            upstream.lines = []
        return lines

    def sent_stamps(self) -> set[tuple[str, int, str]]:
        return {
            (pull.repo, pull.number, pull.updated)
            for upstream in self.upstreams
            for pull in upstream.pulls
        }

    def host_time(self, moment: str | None) -> str:
        """Refuses an answer without a time."""
        if moment is None:
            raise Failure("the host's answer has no Date header")
        return moment

    def trusted(self, details: provider.Details, login: str) -> bool:
        return self.session.trusted(details.repo, login)

    def named(self, details: provider.Details, login: str, association: str = "") -> str:
        return items.labelled(login, self.session.trust_level(details.repo, login, association))

    def line(self, details: provider.Details, what: str) -> str:
        kind = "pr (fork)" if details.fork else details.kind
        by = (
            ""
            if self.trusted(details, details.author)
            else f" by {self.named(details, details.author, details.association)}"
        )
        return f"{details.reference} {kind} {details.state}{by}: {what}"

    def assigned(self, details: provider.Details) -> str:
        if not self.trusted(details, details.author):
            return "assignees changed"
        return f"assignees {', '.join(sorted(details.assignees)) or 'none'}"

    def snapshot(self, target: Target) -> None:
        session = self.session
        found = session.open_items(target.repo)
        target.start = {details.number: details for details in found}
        target.bodies = {details.number: details.body for details in found}
        if self.began is None:
            self.began = self.host_time(session.started)
            # A caller's clock may run ahead of the host's.
            self.given = self.given and min(self.given, self.began)
            self.since = self.given or self.began
        target.read = self.host_time(session.now)

    def end(self, moments: Iterable[str]) -> str:
        """The window's end for lists read at the host's times moments."""
        floor = self.window or self.since
        assert floor is not None  # set by snapshot
        return max(floor, shifted(min(moments), -LOOKBACK))

    def late(self, target: Target, number: int) -> str | None:
        """The time a start item's events are read from, None once the window passed its read.
        Without --since a change in the second of the first answer counts as made before."""
        assert self.began is not None and self.window is not None  # set by begin
        if number not in target.start or self.window >= target.read:
            return None
        return self.window if self.given else max(self.window, shifted(self.began, 1))

    def begin(self) -> list[str]:
        """Reads each open PR's start checks after the --since lists.
        --since moves the start back: each item stamped from then on counts the comments, reviews,
        events and boxes dated from then on."""
        assert self.began is not None  # set by snapshot
        session, lines = self.session, []
        self.bases, self.lists, self.feature_issues, self.histories = {}, {}, {}, {}
        listed = (
            [(target, *session.stamped(target.repo, self.given)) for target in self.targets]
            if self.given
            else []
        )
        self.name = tracking.own_name(self.session)
        upper = self.end([self.host_time(at) for _, _, at in listed] or [self.began])
        self.read_upstreams(upper)
        self.seen = self.sent_stamps() | {
            (target.repo, details.number, stamp)
            for target, stamped, _ in listed
            for details, stamp in stamped
        }
        for target in self.targets:
            target.advanced = dict.fromkeys(target.start, upper)
            for details in target.start.values():
                if (
                    details.kind == "pr"
                    and details.state in ("open", "draft")
                    and not self.goes_upstream(details)
                ):
                    target.latest[details.number] = details
                    found = session.checks(target.repo, details)
                    target.checks[details.number] = self.settle(
                        details,
                        found,
                        None,
                        upper,
                        lines,
                        self.given,
                        ready=self.readied(details, found, self.given or upper),
                    )
        for target, stamped, _ in listed:
            for details, _ in sorted(stamped, key=lambda pair: pair[0].number):
                details = self.completed(details)
                if not self.goes_upstream(details):
                    lines += self.examine(target, details, upper, events=True)
                    target.bodies[details.number] = details.body
        self.window = upper
        return self.returned(lines)

    def readied(self, details: provider.Details, checks: provider.Checks, lower: str) -> str:
        """The time, from lower on, a ready PR holding failed checks last turned ready;
        "" without one."""
        if details.state != "open" or checks.verdict != "failed":
            return ""
        return max(
            (
                event.time
                for event in self.session.events(details.repo, details.number)
                if lower <= event.time and event_change(event, "") == "ready"
            ),
            default="",
        )

    def completed(self, details: provider.Details) -> provider.Details:
        if details.kind != "pr":
            return details
        pull = self.session.pull(details.repo, details.number)
        return replace(
            details,
            fork=pull.fork,
            sha=pull.sha,
            base=pull.base,
            head=pull.head,
            head_repo=pull.head_repo,
        )

    def examine(
        self,
        target: Target,
        details: provider.Details,
        upper: str,
        events: bool = False,
        lower: str | None = None,
    ) -> list[str]:
        """The lines of a stamped item's changes dated before upper.
        An item of the start is compared with its start state, unless events is set;
        any other item is read through its events from since on.
        An `owner <name>` change counts whoever made it.
        An approval without text gives no line, nor does a closing that a merge explains."""
        assert self.began is not None and self.since is not None  # set by snapshot
        before = None if events else target.start.get(details.number)
        replayed = events or lower is not None
        changes = (
            []
            if before is None
            else self.compared(details, before, target.advanced[details.number], upper)
        )
        if before is None or replayed:
            changes += self.read_through(details, lower or self.since, upper)
        last = target.bodies.get(details.number)
        handed = (
            self.handed(details, before.body, self.began, upper, last)
            if before is not None and lower is None
            else self.handed(details, None, lower or self.since, upper, last)
        )
        parts = [
            (
                f"{part.kind} by {self.named(details, part.author, part.association)}",
                part.author,
                part.time,
            )
            for part in self.session.parts(details, self.since)
            if part.time < upper
            and self.trusted(details, part.author)
            and not self.bare_approval(details, part)
        ]
        edited = self.edited(details, lower or self.since, upper, last)
        counted = self.counting(details, changes + edited)
        closings = [what for what in counted if what.split(" ", 1)[0] == "closed"]
        if closings and self.merged(details):
            counted = [what for what in counted if what not in closings]
        whats = counted + handed + self.counting(details, parts)
        return [self.line(details, what) for what in dict.fromkeys(whats)]

    def merged(self, details: provider.Details) -> bool:
        """Whether details is a merged PR, or an issue whose PR merged with no reopening since.
        The PR's own line reports the merge, which the host can date before the closings,
        so that they come in a later window."""
        if details.kind == "pr":
            return details.state == "merged"
        listed = cast("provider.Session", self.listing(details.repo))
        pull = tracking.merged_pull(listed, details)
        return pull is not None and not any(
            event.kind == "reopened" and event.time > pull.closed
            for event in self.session.events(details.repo, details.number)
        )

    def counting(
        self, details: provider.Details, changes: Iterable[tuple[str, str | None, str | None]]
    ) -> list[str]:
        return [
            what
            for what, writer, time in changes
            if self.reaches(details, what.split(" ", 1)[0], writer, time)
        ]

    def reaches(
        self, details: provider.Details, kind: str, writer: str | None, time: str | None
    ) -> bool:
        """Whether this workspace hears of a change of details, whose line opens with the word kind.
        Of another orchestrator's item the writer says nothing: all write as one login."""
        ending = details.kind == "pr" and kind in ("merged", "closed")
        whose = self.whose(details, time)
        if whose == BASE:
            return True
        if whose == OTHER:
            return ending
        return not self.own(writer) and (
            whose == MINE or ending or not self.other_bot(details, writer)
        )

    def whose(self, details: provider.Details, time: str | None) -> str:
        """Whose details is at time, else now.
        MINE: this workspace's, by its Owner line,
        or nobody's that a feature of this workspace is based on.
        BASE: another orchestrator's that a feature of this workspace is based on.
        OTHER: another orchestrator's. NOBODY: none of these, as a PR without its one issue."""
        if self.login is None:
            return NOBODY
        if details.kind == "issue":
            issue = details if self.trusted(details, details.author) else None
        else:
            issue = self.feature(details)
        if issue is None:
            return NOBODY
        owner = self.owner_at(issue, time)
        if self.owns(owner):
            return MINE
        based = self.based(issue.repo).get(issue.key, ())
        built_on = any(self.owns(self.owner_at(feature, time)) for feature in based)
        if not orchestrator.names(owner):
            return MINE if built_on else NOBODY
        return BASE if built_on else OTHER

    def owner_at(self, issue: provider.Details, time: str | None) -> str | None:
        """The name in a feature issue's Owner line; None for another issue."""
        if tracking.title_branch(issue.title) is None:
            return None
        return tracking.owner_of(
            issue.body if time is None else body_at(*self.history(issue), time)
        )

    def compared(
        self, details: provider.Details, before: provider.Details, lower: str, upper: str
    ) -> list[tuple[str, str | None, str | None]]:
        """[(what, writer, time)] of each change of details since its state before,
        with the events read from lower to upper."""
        whats = [transition(before.state, details.state)] if before.state != details.state else []
        if sorted(before.assignees) != sorted(details.assignees):
            whats.append(self.assigned(details))
        made = self.made(details, lower, upper) if whats else []
        return [
            self.by(details, what, writer, time)
            for what in whats
            for writer, time in [(actor, at) for change, actor, at in made if change == what]
            or [(None, None)]
        ]

    def read_through(
        self, details: provider.Details, lower: str, upper: str
    ) -> list[tuple[str, str | None, str | None]]:
        """[(what, writer, time)] of each change dated from lower to upper."""
        opener = self.trusted(details, details.author)
        changes: list[tuple[str, str | None, str | None]] = (
            [(f"opened by {self.named(details, details.author)}", details.author, details.created)]
            if opener and lower <= details.created < upper
            else []
        )
        changes += [
            self.by(details, what, writer, time)
            for what, writer, time in self.made(details, lower, upper)
        ]
        return changes

    def edited(
        self, details: provider.Details, lower: str, upper: str, last: str | None = None
    ) -> list[tuple[str, str | None, str | None]]:
        """[(what, writer, time)] of each edit of the text, dated from lower to upper,
        of a PR or of a core author's issue.
        last: the issue's body at the last lists.
        Where a proxy hides the edits, the change since last counts as one, by nobody known,
        also where it is dated from upper on: only this poll can tell it.
        An edit of an issue gives `checked <text>` for each box it checks.
        `title edited` and `description edited` report a person of the core trust level,
        the latter not for an edit that only checks boxes.
        A core bot is agents', of this workspace or of another.
        Where agents have no identity neither: agents and the user write as one login."""
        issue = details.kind == "issue"
        if issue and not self.trusted(details, details.author):
            return []
        history = self.history(details)[1] if issue else None
        # (the body before, the edit) of each edit of an issue that another than the agents made
        pairs = [
            (then.body, edit)
            for then, edit in zip(history or (), (history or ())[1:])
            if lower <= edit.time < upper and not self.own(edit.editor)
        ]
        if issue and history is None and last is not None:
            pairs = [(last, provider.Edit(details.updated, "", details.body))]
        changes = self.checked(details, pairs, upper)
        if self.login is None:
            return changes
        if not issue:
            history = self.session.body_history(details, lower)[1]
        reworded = {
            (edit.time, edit.editor) for then, edit in pairs if not only_checks(then, edit.body)
        }
        return changes + [
            (f"{edit.field} edited", edit.editor, edit.time)
            for edit in self.session.text_edits(details, history, lower)
            if edit.time < upper
            and not is_bot(edit.editor)
            and not self.own(edit.editor)
            and self.trusted(details, edit.editor)
            and (not issue or edit.field == "title" or (edit.time, edit.editor) in reworded)
        ]

    def checked(
        self, issue: provider.Details, pairs: list[tuple[str, provider.Edit]], upper: str
    ) -> list[tuple[str, str | None, str | None]]:
        """[(what, writer, time)] of each box an edit of pairs, (the body before, the edit), checks.
        what holds the box's text only where a core author wrote that,
        which the whole history tells."""
        found = [(text, edit) for then, edit in pairs for text in newly_checked(then, edit.body)]
        if not found:
            return []
        edits = self.session.body_history(issue)[1]
        authors = adders(edits or [], upper, lambda text: set().union(*body.boxes(text)))
        changes = []
        for text, edit in found:
            author = authors[text][0] if text in authors else None
            if author is not None and self.trusted(issue, author):
                changes.append(self.by(issue, f"checked {text}", edit.editor, edit.time))
            else:
                by = f" by {self.writer(issue, edit.editor)}" if edit.editor else ""
                changes.append((f"box checked{by}", edit.editor, edit.time))
        return changes

    def handed(
        self,
        details: provider.Details,
        start: str | None,
        lower: str,
        upper: str,
        last: str | None = None,
    ) -> list[str]:
        """[`owner <name>`] for a core author's feature issue whose Owner line names this workspace
        at lower or in an edit from lower to upper, and another name, or none, at upper.
        start: the body at lower where already read.
        last: the body at the last lists, which alone counts where a proxy hides the edits.
        Reads the edit history only where the Owner line names another than this workspace."""
        if (
            self.name is None
            or details.kind != "issue"
            or tracking.title_branch(details.title) is None
            or not self.trusted(details, details.author)
            or self.owns(tracking.owner_of(details.body))
        ):
            return []
        current, edits = self.history(details)
        if edits is None:
            owner, held = tracking.owner_of(details.body), [last or ""]
        else:
            owner = tracking.owner_of(body_at(current, edits, upper))
            held = [start if start is not None else body_at(current, edits, lower)]
            held += [edit.body for edit in edits if lower <= edit.time < upper]
        if self.owns(owner) or not any(self.owns(tracking.owner_of(text)) for text in held):
            return []
        return [f"owner {owner or 'none'}"]

    def other_bot(self, details: provider.Details, writer: str | None) -> bool:
        return (
            self.login is not None
            and writer is not None
            and is_bot(writer)
            and not self.own(writer)
            and self.trusted(details, writer)
        )

    def history(self, issue: provider.Details) -> tuple[str, list[provider.Edit] | None]:
        """Session.body_history of issue from since on, read once per lists."""
        if issue.key not in self.histories:
            self.histories[issue.key] = self.session.body_history(issue, self.since)
        return self.histories[issue.key]

    def feature(self, pull: provider.Details) -> provider.Details | None:
        """The feature issue of pull (tracking.pull_feature)."""
        if pull.key not in self.feature_issues:
            listed = cast("provider.Session", self.listing(pull.repo))
            self.feature_issues[pull.key] = tracking.pull_feature(listed, pull)
        return self.feature_issues[pull.key]

    def listing(self, repo: str) -> Listed:
        """The session serving repo's open issues from one read of their list."""
        key = repo.lower()
        if key not in self.lists:
            self.lists[key] = Listed(self.session, repo)
        return self.lists[key]

    def based(self, repo: str) -> dict[tuple[str, int], list[provider.Details]]:
        if repo.lower() not in self.bases:
            issues, children = (
                tracking.Issues(cast("provider.Session", self.listing(repo)), [repo]),
                collections.defaultdict(list),
            )
            for feature in issues.features():
                try:
                    named = tracking.base_named(issues, feature)
                except WorkspaceRefusal:
                    continue
                except provider.HostError as error:
                    if error.status not in epic.GONE:
                        raise
                    continue
                if named is not None and named[1] is not None:
                    children[named[1].key].append(feature)
            self.bases[repo.lower()] = children
        return self.bases[repo.lower()]

    def made(self, details: provider.Details, lower: str, upper: str) -> list[tuple[str, str, str]]:
        """[(what, actor, time)] of each event of the item that makes a change,
        dated from lower to upper."""
        changes = [
            (event_change(event, self.assigned(details)), event.actor, event.time)
            for event in self.session.events(details.repo, details.number)
            if lower <= event.time < upper
        ]
        return [(what, actor, time) for what, actor, time in changes if what]

    def by(
        self, details: provider.Details, what: str, writer: str | None, time: str | None
    ) -> tuple[str, str | None, str | None]:
        """(what, writer, time); what names writer where writer is a bot,
        the agents' account or outside the core trust level."""
        if writer is None:
            return what, writer, time
        if not is_bot(writer) and not self.own(writer) and self.trusted(details, writer):
            return what, writer, time
        return f"{what} by {self.writer(details, writer)}", writer, time

    def writer(self, details: provider.Details, login: str) -> str:
        opener = not is_bot(login) and login.lower() == details.author.lower()
        return self.named(details, login, details.association if opener else "")

    @functools.cached_property
    def login(self) -> str | None:
        """The agents' login, lowercased; None where agents have no identity."""
        return tracking.agents_login(self.session).lower() if self.session.identified() else None

    def own(self, writer: str | None) -> bool:
        """Whether writer, a login, is the agents'."""
        return writer is not None and self.login is not None and writer.lower() == self.login

    def owns(self, owner: str | None) -> bool:
        """Whether owner, the name in an Owner line, is this workspace's."""
        return orchestrator.same(owner, self.name)

    def settle(
        self,
        details: provider.Details,
        checks: provider.Checks,
        before: provider.Checks | None,
        upper: str,
        lines: list[str],
        lower: str | None = None,
        ready: str = "",
    ) -> provider.Checks:
        """checks as kept: a finish, or a turn to ready, dated at or after upper stays pending,
        for the next lists.
        Appends the line of conflicting or failed checks that finished since before,
        or at or after lower;
        a PR holding failed checks prints too where it turned ready (at ready).
        A head without runs that the host judged keeps its verdict while the host judges it anew,
        and prints a line where a later judgement differs from it,
        none where its date precedes the --since given."""
        judged = (
            before is not None
            and not before.runs
            and not checks.runs
            and before.head == checks.head
        )
        if checks.verdict == "pending" and judged and before.verdict in ("conflicting", "passed"):
            return before
        if checks.verdict == "pending" or max(checks.finished, ready) >= upper:
            return replace(checks, verdict="pending")
        finished = before is not None and (
            before.verdict == "pending"
            or before.head != checks.head
            or (before.verdict, checks.verdict) == ("passed", "failed")
        )
        if judged and before.verdict in ("conflicting", "passed"):
            finished = checks.verdict != before.verdict
        if judged and self.given and checks.finished < self.given:
            finished = False
        since = lower is not None and checks.finished >= lower
        # Without runs, finished dates the head or the PR, no verdict.
        ran = checks.finished if checks.runs else ""
        if (
            checks.verdict != "passed"
            and (finished or ready or since)
            and self.counted(details, checks, max(ran, ready))
        ):
            lines.append(self.checks_line(details, checks))
        return checks

    def counted(self, details: provider.Details, checks: provider.Checks, time: str) -> bool:
        """time: of the runs' finish, or of the turn to ready, that brings the line;
        "" for now."""
        draft_failed = details.state == "draft" and checks.verdict == "failed"
        if self.login is None:
            return not draft_failed
        whose = self.whose(details, time or None)
        if draft_failed:
            return whose == MINE
        if whose != NOBODY:
            return whose in (MINE, BASE)
        key = (details.repo.lower(), checks.head)
        if key not in self.pushers:
            data = self.session.get(self.session.host.commit_url(details.repo, checks.head))[0]
            self.pushers[key] = (
                (data.get("author") if isinstance(data, dict) else None) or {}
            ).get("login")
        return not self.other_bot(details, self.pushers[key])

    def checks_line(self, details: provider.Details, checks: provider.Checks) -> str:
        trusted = self.trusted(details, details.author) and not details.fork
        if checks.verdict == "conflicting":
            return self.line(details, self.conflict(details, trusted))
        if trusted:
            jobs = checks.described()
        else:
            counts = collections.Counter(run.result for run in checks.runs)
            jobs = ", ".join(f"{count} {result}" for result, count in sorted(counts.items()))
        fix = ""
        if details.state == "open" and self.trusted(details, details.author):
            fix = f"; run `epc pr draft {items.fix_item(details, self.cwd)}`"
        return self.line(details, f"checks failed ({jobs}){fix}")

    def conflict(self, details: provider.Details, named: bool) -> str:
        """named: the line gives the commands; a ready PR returns to draft first."""
        text = f"conflicts with {details.base}"
        if not named:
            return text
        merge = items.merge_command(details, self.cwd)
        if details.state == "open":
            return f"{text}; run `epc pr draft {items.fix_item(details, self.cwd)}`, then {merge}"
        return f"{text}; run {merge}"

    def poll(self) -> list[str]:
        """The lines of the changes; updates the targets once every read succeeds."""
        assert self.window is not None  # set by begin
        session, self.bases, self.lists = self.session, {}, {}
        self.feature_issues, self.histories = {}, {}
        listed = [(target, *session.stamped(target.repo, self.window)) for target in self.targets]
        self.name = tracking.own_name(self.session)
        upper = self.end([self.host_time(at) for _, _, at in listed])
        self.read_upstreams(upper)
        lines, kept, seen = [], [], self.sent_stamps()
        for target, stamped, _ in listed:
            start, advanced = dict(target.start), dict(target.advanced)
            latest, checks = dict(target.latest), dict(target.checks)
            bodies = dict(target.bodies)
            awaiting = set(target.awaiting)
            numbers = {details.number for details, _ in stamped}
            for details, stamp in sorted(stamped, key=lambda pair: pair[0].number):
                details = self.completed(details)
                if self.goes_upstream(details):
                    continue
                seen.add((target.repo, details.number, stamp))
                late = self.late(target, details.number)
                # The list may hold a change dated from upper on; the next lists hold the item.
                ahead = stamp >= upper
                lines += self.examine(target, details, upper, events=ahead, lower=late)
                bodies[details.number] = details.body
                if not ahead and details.number in start:
                    start[details.number] = replace(
                        start[details.number], state=details.state, assignees=details.assignees
                    )
                    advanced[details.number] = upper
                if details.kind == "pr" and details.state in ("open", "draft"):
                    latest[details.number] = details
                    found = session.checks(target.repo, details)
                    checks[details.number] = self.settle(
                        details,
                        found,
                        checks.get(details.number),
                        upper,
                        lines,
                        ready=self.readied(details, found, self.window),
                    )
                    awaiting.discard(details.number)
                    if found.verdict == "pending" and checks[details.number].verdict != "pending":
                        awaiting.add(details.number)
                elif not ahead:
                    latest.pop(details.number, None)
                    checks.pop(details.number, None)
                    awaiting.discard(details.number)
            for number, details in latest.items():
                before = checks[number]
                if number not in numbers and (
                    before.verdict == "pending"
                    or number in awaiting
                    or before.verdict == "passed"
                    # A check can still fail on the same head, which does not stamp the PR.
                    and self.counted(details, replace(before, verdict="failed"), "")
                ):
                    found = session.checks(target.repo, details)
                    if found.verdict == before.verdict != "pending":
                        awaiting.discard(number)
                    elif found.verdict != "pending":
                        awaiting.discard(number)
                        # A push the lists lag behind leaves the stored head superseded;
                        # judge the current one.
                        details = self.completed(details)
                        latest[number] = details
                        if details.sha != found.head:
                            found = session.checks(target.repo, details)
                    checks[number] = self.settle(details, found, before, upper, lines)
            kept.append((target, start, advanced, bodies, latest, checks, awaiting & latest.keys()))
        for target, start, advanced, bodies, latest, checks, awaiting in kept:
            target.start, target.advanced, target.bodies = start, advanced, bodies
            target.latest, target.checks = latest, checks
            target.awaiting = awaiting
        self.window, self.changed, self.seen = upper, bool(seen - self.seen), seen
        heads = {found.head for target in self.targets for found in target.checks.values()}
        self.pushers = {key: login for key, login in self.pushers.items() if key[1] in heads}
        return self.returned(lines)


def targets_of(
    repo_option: str | None,
    cwd: str | Path,
    err: TextIO,
    label: str = "epc watch",
) -> list[tuple[provider.GitHub, Target]]:
    """(host, Target) of each repo to watch; writes a note on err for each repo skipped."""
    if repo_option is not None:
        if not items.REPO.fullmatch(repo_option):
            raise Failure(f"-R takes <owner>/<repo>, not {repo_option!r}")
        return [(provider.PROVIDERS[0], Target(repo_option))]
    held = layout.find_workspace(Path(cwd))
    if held is not None:
        try:
            origins = [
                (name, config.origin(entry))
                for name, entry in config.load_workspace(held).repos.items()
            ]
        except config.ConfigError as error:
            raise Failure(str(error)) from None
    else:
        root = layout.checkout_root(Path(cwd))
        if root is None:
            raise Failure(
                "this folder is not in a checkout or workspace; run from one, or pass -R <owner>/<repo>"
            )
        origins = [(root.name, provider.origin_url(root))]
    out = []
    for name, url in origins:
        host, repo = provider.provider(url)
        if host is None:
            print(
                f"{label}: skipped {name}: its origin, {url or 'unset'}, is not on GitHub",
                file=err,
            )
        else:
            assert repo is not None
            out.append((host, Target(repo)))
    return out


def upstreams_of(repo_option: str | None, cwd: str | Path) -> list[Upstream]:
    """The upstreams of the workspace holding cwd, or the one that repo_option names."""
    root = layout.find_workspace(Path(cwd))
    if root is None:
        return []
    try:
        ws = config.load_workspace(root)
        named = [(repo, tracking.upstream_of(ws, repo)) for repo in ws.repos]
        named = [
            (repo, name, tracking.served(ws, repo)[1])
            for repo, name in named
            if name and tracking.served(ws, repo)[0]
        ]
    except config.ConfigError:
        return []  # targets_of refuses it where the watch needs the workspace
    out: dict[str, Upstream] = {}
    for repo, name, own in named:
        if repo_option is None or repo_option.lower() == name.lower():
            out.setdefault(name.lower(), Upstream(name)).forks[repo] = own
    return list(out.values())


class Waiter:
    """Reads through one Watch, waiting out a host failure and reading again,
    after INTERVAL or the longer wait the host names; a refused token raises."""

    def __init__(
        self,
        label: str,
        err: TextIO,
        sleep: Callable[[float], object],
    ) -> None:
        turn.load_kit()
        self.label, self.err, self.sleep = label, err, sleep
        # open sets both before any read.
        self.session: provider.Session | None = None
        self.watch: Watch | None = None
        self.said: set[str] = set()

    def pause(self, wait: float = 0) -> None:
        self.sleep(max(INTERVAL, wait))

    def retrying(self, line: object, error: provider.HostError | None) -> None:
        """Prints a failure to be retried once: a limit once for each end, else once for each
        error, or line without one."""
        key = str(line if error is None else error.note if error.limited else error)
        if key not in self.said:
            self.said.add(key)
            print(f"{self.label}: retrying: {line}", file=self.err)

    def attempt(self, action: Callable[..., T], *args: object) -> T:
        while True:
            try:
                result = action(*args)
            except provider.HostError as error:
                if error.status == 200 or (
                    self.session is not None and self.session.host.refused(error)
                ):
                    raise
                self.retrying(error, error)
                self.pause(error.wait)
                continue
            while self.watch is not None and self.watch.unread:
                self.retrying(*self.watch.unread.pop(0))
            return result

    def open(
        self,
        repo_option: str | None,
        since: str | None,
        cwd: str | Path,
        bounds: Mapping[str, str] | None = None,
    ) -> list[str]:
        """The lines of the changes since the watch began, once its targets are read.
        bounds: owner/repo of an upstream -> the bound it was last read to."""
        found = targets_of(repo_option, cwd, self.err, self.label)
        if not found:
            # Only epc watch takes -R.
            other = ", or pass -R <owner>/<repo>" if self.label == "epc watch" else ""
            raise Failure(f"no repo left to watch; run in a workspace with a GitHub repo{other}")
        session = self.session = provider.session_of(found[0][0], cwd)
        watch = self.watch = Watch(session, since, cwd)
        for _, target in found:
            try:
                self.attempt(watch.snapshot, target)
            except provider.HostError as error:
                if error.status in (401, 403):
                    raise
                print(f"{self.label}: skipped {target.repo}: {error}", file=self.err)
                continue
            watch.targets.append(target)
        if not watch.targets:
            raise Failure("no repo left to watch; check the token's access to the repos above")
        assert watch.since is not None  # set by snapshot
        watch.upstreams = upstreams_of(repo_option, cwd)
        for upstream in watch.upstreams:
            upstream.bound = min((bounds or {}).get(upstream.repo, watch.since), watch.since)
        return self.attempt(watch.begin)


def main(
    repo_option: str | None = None,
    since: str | None = None,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    sleep: Callable[[float], object] = time.sleep,
) -> int:
    """The exit status: 0 after a change, 1 on another host failure."""
    waiter = Waiter("epc watch", err, sleep)
    try:
        lines = waiter.open(repo_option, since, cwd)
        watch = waiter.watch
        assert watch is not None
        while not lines:
            waiter.pause()
            lines = waiter.attempt(watch.poll)
    except (Failure, items.Failure, provider.HostError) as error:
        style.emit(f"epc watch: {error}", style.FAILED, err)
        return 1
    for line in lines:
        print(line, file=out)
    # The next watch passes over nothing that an unread upstream still holds.
    # One that refuses for good would hold it back for ever; its note names the time.
    assert watch.window is not None
    bounds = [upstream.bound for upstream in watch.upstreams if not upstream.refused]
    print(f"since {min([watch.window, *bounds])}", file=out)
    return 0
