"""Waits for a change the user or CI made to the PRs and issues on the code host, prints a line
per change, then `since <time>`, and exits 0.

A change: a state (merged, closed, reopened, ready, draft), the assignees, a box checked under Needs
A change: a state (merged, closed, reopened, ready, draft), the assignees, a box checked under Needs
attention, a comment, review or review comment by a core author, a PR's pending checks finished, a new
item by a core author. A body edit alone is none. Each change has its writer: a comment's or review's
author, a state change's event actor, an assignee change's assigner, a box's editor in the body's edit
history, an item's author for its opening. A box is matched across edits by its name where it has one,
else by its text. A change the agents' bot made is left out; a line of a change by another bot or by an
author outside core names its writer. Each author a line names carries its trust level, `<login> (<trust level>)`: the
opener's from its association on the item, any other writer outside core `community`, a bot's from its
app's owner. With the agents' app, a change by another bot whose app's owner is core counts only on a
feature the agents' bot owned when the change was made, its feature issue's Owner line then naming that
bot, and on the base of a feature it then owned: each one's feature issue and the PRs whose Closes or
Feature line names it. A feature issue's Owner line naming the agents' bot at the start or in an edit
since, and another login at the lists, is the change `owner <login>`, `owner none` where the line goes,
its writer the editor who last changed the line; with --pr, the feature issue each PR's Closes or
Feature line names is read at the start, and later for that change alone. Finished checks count
whoever pushed the head, its commit's author; with the agents' app, a push by another bot whose app's
owner is core counts only on a PR --pr names and a PR of a feature owned, or the base of one owned,
when the checks finished.
After the lines of a change holding a merge, it runs `epc sync` in the workspace, then prints
`since <time>`; a failed sync prints its error and the exit stays 0.

The start reads each repo's open items (with --pr, the PRs named) and each open PR's checks. Each
interval one request per repo lists the items the host stamped since the last lists; once every list
is in, an item of the start is compared, as the list holds it, with its start state, reading the
events of one whose state or assignees changed and the edit history of one with a box checked, then
its start state takes the list's state and assignees; any other is read through its events and its
body's edit history, and each is read for its comments and reviews; a stamped PR's checks are read
again, and checks still pending each interval. With the agents' app, a stamped feature issue whose
Owner line names a login other than the agents' bot, or none, is read through its body's edit
history for its Owner line, as are the feature issue of an item holding another bot's change and the
open feature issues whose Base lines name it. Only what is dated before the earliest list's time
counts: an item stamped later is read through its events and edit history up to then, and the rest
waits for the next lists. A repo's start read may answer after the second of the first answer; the
first lists then also read its start items' events dated from the next second on. --since moves the
start back: for each item stamped from that time on, its comments, reviews and events dated from then
on count, as does each Needs attention box its body's edit history shows unchecked or absent then and
checked at the lists, and checks finished since. The last line's time is where a following
`epc watch --since` resumes. The interval starts at 30 s and lengthens to 5 min over an hour of quiet.
Network errors, server errors and rate limits are retried; another host failure exits 1.

Usage: epc watch [--pr <item>...] [-R <owner>/<repo>] [--since <time>]
  without --pr: every repo of the workspace, else the checkout's, -R naming one repo alone;
  <item> is <n>, #<n>, <owner>/<repo>#<n> or its URL; <time> is ISO 8601, UTC unless it names an
  offset

Environment: those of epicycle.provider.
"""

import collections
import datetime
import functools
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from epicycle import body, config, epic, items, launcher, layout, provider, tracking, workspace

START = 30
CEILING = 300
# Seconds without a change until the interval reaches CEILING.
RAMP = 3600
# An issue event -> the state change it makes.
STATE_EVENTS = {"closed": "closed", "reopened": "reopened", "merged": "merged", "ready_for_review": "ready",
                "convert_to_draft": "draft"}


class Failure(Exception):
    """A refusal or a host failure; the command exits 1."""


def interval(idle):
    """Seconds to the next poll after idle seconds without a change: START rising linearly to
    CEILING at RAMP."""
    return min(CEILING, START + (CEILING - START) * idle / RAMP)


def stamp(text):
    """The ISO 8601 time text in the host's format, UTC; a time without an offset is UTC."""
    moment = datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc).strftime(provider.STAMP)


def transition(before, after):
    """The word of a state change: merged, closed, reopened, ready or draft."""
    if after in ("merged", "closed"):
        return after
    if before in ("merged", "closed"):
        return "reopened"
    return "ready" if after == "open" else "draft"


def event_change(event, assignees):
    """The change an event makes, or None; assignees: the words of an assignee change."""
    if event.kind in STATE_EVENTS:
        return STATE_EVENTS[event.kind]
    if event.kind in ("assigned", "unassigned"):
        return assignees
    if event.kind == "renamed" and event.rename:
        was, now = (title.startswith(provider.DRAFT_PREFIX) for title in event.rename)
        if was != now:
            return "draft" if now else "ready"
    return None


def is_bot(login):
    """Whether login, None where unread, is a bot's."""
    return login is not None and login.lower().endswith("[bot]")


def body_at(current, edits, time):
    """The body at time from its edits, oldest first: the last edit's before time, else the original,
    the earliest edit's where the body was edited; current, the body, without edits."""
    before = [edit for edit in edits if edit.time < time]
    return (before[-1] if before else edits[0]).body if edits else current


def box_key(text):
    """The key matching a Needs attention box across edits: its name, else its text."""
    return body.name_of(text) or text


def newly_checked(then, now):
    """The texts of the Needs attention boxes checked in body now and unchecked or absent in body then,
    sorted."""
    held = {box_key(text) for text in body.boxes(then)[1]}
    return sorted(text for text in body.boxes(now)[1] if box_key(text) not in held)


def checkers(edits, upper):
    """Needs attention box key -> (the editor, the time) of the last edit before upper checking it; edits
    oldest first."""
    out, held = {}, set()
    for edit in edits:
        if edit.time >= upper:
            break
        checked = {box_key(text) for text in body.boxes(edit.body)[1]}
        out.update((key, (edit.editor, edit.time)) for key in checked - held)
        held = checked
    return out


class Listed:
    """session, reading repo's open issues once and serving the details of one of them from that list."""

    def __init__(self, session, repo):
        self.session, self.repo = session, repo

    def __getattr__(self, name):
        return getattr(self.session, name)

    @functools.cached_property
    def opened(self):
        """number -> the Details of each of repo's open issues."""
        return {issue.number: issue for issue in self.session.open_issues(self.repo)}

    def open_issues(self, repo):
        return list(self.opened.values()) if repo.lower() == self.repo.lower() else self.session.open_issues(repo)

    def details(self, repo, number):
        if repo.lower() == self.repo.lower() and number in self.opened:
            return self.opened[number]
        return self.session.details(repo, number)


@dataclass
class Target:
    """A repo under watch."""

    repo: str  # owner/repo
    prs: object  # the numbers --pr names; None watches every item
    # number -> Details at the start, a compared item's state and assignees those of the last lists.
    start: dict = field(default_factory=dict)
    advanced: dict = field(default_factory=dict)  # number -> the lists' time its start state took
    latest: dict = field(default_factory=dict)  # number -> Details of each open PR as last read
    checks: dict = field(default_factory=dict)  # number -> Checks of each open PR as last read
    # The second after began where its start read answered later: the first poll reads its start
    # items' events from then on, besides comparing them with their start state.
    late: str = None
    # With --pr and the agents' app: the numbers of the feature issues the named PRs' Closes or Feature
    # lines name, read for their Owner line alone.
    features: set = field(default_factory=set)

    def scoped(self, details):
        return self.prs is None or (details.kind == "pr" and details.number in self.prs)


class Watch:
    """The watch of targets through one Session.

    given   --since, or None
    began   the host's time at its first answer
    since   given, else began: changes are dated from then on
    window  the host's time the next lists start from: each change dated before it is examined
    """

    def __init__(self, session, given):
        self.session, self.given, self.targets = session, given, []
        self.began = self.since = self.window = None
        self.merged = False  # whether a line printed names a merge
        self.bases = {}  # owner/repo, lowered -> based(owner/repo)
        self.feature_issues = {}  # an item's key -> the Details of its feature issue, None for none; per lists
        self.histories = {}  # a feature issue's key -> its body_edits from since on; per lists
        self.pushers = {}  # (owner/repo lowered, sha) -> the login of the commit's author, None where unlinked

    def host_time(self, moment):
        """moment, the host's time at an answer; refuses an answer without one."""
        if moment is None:
            raise Failure("the host's answer holds no Date header; check EPICYCLE_GITHUB_API")
        return moment

    def trusted(self, details, login):
        """Whether login is of the core trust level in details' repo."""
        return self.session.trusted(details.repo, login)

    def named(self, details, login, association=""):
        """`<login> (<trust level>)` in details' repo; association: the host's author_association on login's text."""
        return items.labelled(login, self.session.trust_level(details.repo, login, association))

    def line(self, details, what):
        """`<owner>/<repo>#<n> <kind> <state>: <what>`, the opener named after the state where it is
        outside the core trust level."""
        kind = "pr (fork)" if details.fork else details.kind
        by = "" if self.trusted(details, details.author) else \
            f" by {self.named(details, details.author, details.association)}"
        return f"{details.reference} {kind} {details.state}{by}: {what}"

    def assigned(self, details):
        """The words of an assignee change; the logins for a core opener's item alone."""
        if not self.trusted(details, details.author):
            return "assignees changed"
        return f"assignees {', '.join(sorted(details.assignees)) or 'none'}"

    def snapshot(self, target):
        """Reads target's start state."""
        session = self.session
        if target.prs is None:
            found = session.open_items(target.repo)
        else:
            found = [session.details(target.repo, number) for number in sorted(target.prs)]
            issue = next((details for details in found if details.kind != "pr"), None)
            if issue is not None:
                raise Failure(f"{issue.reference} is an issue; --pr takes PRs")
        target.start = {details.number: details for details in found}
        if self.began is None:
            self.began = self.host_time(session.started)
            self.since = self.given or self.began
        if self.given is None and self.host_time(session.now) > self.began:
            target.late = (datetime.datetime.strptime(self.began, provider.STAMP)
                           + datetime.timedelta(seconds=1)).strftime(provider.STAMP)

    def note_features(self):
        """With the agents' app, notes on each target of a --pr watch the feature issues its PRs' Closes or
        Feature lines name, adding a target for a repo holding one and no named PR."""
        if self.bot is None:
            return
        held = {target.repo.lower(): target for target in self.targets}
        for target in list(self.targets):
            if target.prs is None:
                continue
            for details in target.start.values():
                issue = tracking.pull_feature(self.session, details)
                if issue is None:
                    continue
                if issue.repo.lower() not in held:
                    held[issue.repo.lower()] = Target(issue.repo, set())
                    self.targets.append(held[issue.repo.lower()])
                held[issue.repo.lower()].features.add(issue.number)

    def handoff(self, details, upper):
        """The `owner <login>` line of a feature issue a --pr watch follows, its Owner line read from
        since to upper."""
        return [self.line(details, what) for what, writer in self.handed(details, None, self.since, upper)
                if not self.own(writer)]

    def begin(self):
        """Reads each open PR's start checks after the --since lists; the lines of the changes
        dated from --since to those lists."""
        session, lines, self.bases, self.feature_issues, self.histories = self.session, [], {}, {}, {}
        listed = [(target, *session.stamped(target.repo, self.given)) for target in self.targets] \
            if self.given else []
        upper = min(self.host_time(at) for _, _, at in listed) if listed else self.began
        for target in self.targets:
            for details in target.start.values():
                if details.kind == "pr" and details.state in ("open", "draft"):
                    target.latest[details.number] = details
                    target.checks[details.number] = self.settle(
                        details, session.checks(target.repo, details), None, upper, lines, self.given)
        for target, stamped, _ in listed:
            for details, _ in sorted(stamped, key=lambda pair: pair[0].number):
                if target.scoped(details):
                    lines += self.examine(target, self.completed(details), upper, events=True)
                elif details.number in target.features:
                    lines += self.handoff(details, upper)
        self.window = upper
        return lines

    def completed(self, details):
        """An item of a list, a PR with its fork and head read from its pulls entry."""
        if details.kind != "pr":
            return details
        pull = self.session.pull(details.repo, details.number)
        return replace(details, fork=pull.fork, sha=pull.sha)

    def examine(self, target, details, upper, events=False, lower=None):
        """The lines of a stamped item's changes dated before upper. An item of the start is compared
        with its start state, unless events is set. An item without a start state is read through its
        events from since on. With events or lower, the item is read through its events and its body's
        edit history from lower on (default since). Its comments and reviews count too. A change the
        agents' bot made is left out; so is a peer bot's change on an item outside the owned features and
        their bases at the change's time; an `owner <login>` change counts whoever made it."""
        before = None if events else target.start.get(details.number)
        history = events or lower is not None
        changes = [] if before is None else \
            self.compared(details, before, target.advanced.get(details.number, self.began), upper)
        if before is None or history:
            changes += self.read_through(details, lower or self.since, upper, history)
        handed = self.handed(details, before.body, self.began, upper) if before is not None else \
            self.handed(details, None, lower or self.since, upper)
        parts = [(f"{part.kind} by {self.named(details, part.author, part.association)}", part.author, part.time)
                 for part in self.session.parts(details, self.since)
                 if part.time < upper and self.trusted(details, part.author)]
        whats = self.counting(details, changes) + [what for what, writer in handed if not self.own(writer)] \
            + self.counting(details, parts)
        self.merged = self.merged or any(what.partition(" by ")[0] == "merged" for what in whats)
        return [self.line(details, what) for what in dict.fromkeys(whats)]

    def counting(self, details, changes):
        """The whats of changes, (what, writer, time), that count: the agents' bot's left out, a peer bot's
        kept on an item followed at its time."""
        return [what for what, writer, time in changes if not self.own(writer)
                and (not self.peer(details, writer) or self.followed(details, time))]

    def compared(self, details, before, lower, upper):
        """(what, writer, time) of each change of an item of the start since its start state before, taken at
        lower. A state or assignee change's writers are the actors of the events making it, dated from
        lower on; a box's writer is the editor who last checked it."""
        whats = [transition(before.state, details.state)] if before.state != details.state else []
        if sorted(before.assignees) != sorted(details.assignees):
            whats.append(self.assigned(details))
        made = self.made(details, lower, upper) if whats else []
        changes = [self.by(details, what, writer, time) for what in whats
                   for writer, time in [(actor, at) for change, actor, at in made if change == what] or [(None, None)]]
        if self.trusted(details, details.author):
            checked = newly_checked(before.body, details.body)
            if checked:
                by = checkers(self.session.body_edits(details.repo, details.number, self.began)[1], upper)
                changes += [self.by(details, f"checked {text}", *by.get(box_key(text), (None, None)))
                            for text in checked]
        return changes

    def read_through(self, details, lower, upper, boxes):
        """(what, writer, time) of each change dated from lower to upper, read through the item's opening and
        events; with boxes, also the Needs attention boxes its body's edit history shows newly checked
        from lower to upper."""
        opener = self.trusted(details, details.author)
        changes = [(f"opened by {self.named(details, details.author)}", details.author, details.created)] \
            if opener and lower <= details.created < upper else []
        made = self.made(details, lower, upper)
        merged = any(what == "merged" for what, _, _ in made)
        changes += [self.by(details, what, writer, time) for what, writer, time in made
                    if not (what == "closed" and merged)]
        if boxes and opener and details.created < lower:
            current, edits = self.session.body_edits(details.repo, details.number, lower)
            by = checkers(edits, upper)
            changes += [self.by(details, f"checked {text}", *by.get(box_key(text), (None, None)))
                        for text in newly_checked(*(body_at(current, edits, time) for time in (lower, upper)))]
        return changes

    def handed(self, details, start, lower, upper):
        """[(`owner <login>`, its writer)] of a core author's feature issue, with the agents' app, whose
        Owner line names the agents' bot at lower or in an edit from lower to upper, and another login, or
        none, at upper; its writer the editor of the last edit changing the line. start: the body at lower,
        else read from the edit history; the history is read only where the item's Owner line names a login
        other than the agents' bot, or none."""
        if self.bot is None or details.kind != "issue" or tracking.title_branch(details.title) is None \
                or not self.trusted(details, details.author) or self.own(tracking.owner_of(details.body)):
            return []
        current_body, edits = self.session.body_edits(details.repo, details.number, lower)
        owner = tracking.owner_of(body_at(current_body, edits, upper))
        then = tracking.owner_of(start if start is not None else body_at(current_body, edits, lower))
        owned, editor = self.own(then), None
        for edit in edits:
            if lower <= edit.time < upper:
                named = tracking.owner_of(edit.body)
                owned = owned or self.own(named)
                editor = edit.editor if named != then else editor
                then = named
        return [(f"owner {owner or 'none'}", editor)] if owned and not self.own(owner) else []

    def peer(self, details, writer):
        """Whether writer is a bot of an app whose owner is core, the agents' bot aside, with the agents'
        app."""
        return self.bot is not None and is_bot(writer) and not self.own(writer) and self.trusted(details, writer)

    def followed(self, details, time=None):
        """Whether details is the feature issue of a feature the agents' bot owns at time, or of the base of
        a feature it owns at time, or a PR whose Closes or Feature line names one."""
        issue = self.feature(details)
        return issue is not None and any(self.owned_at(feature, time)
                                         for feature in [issue, *self.based(issue.repo).get(issue.key, ())])

    def owned_at(self, issue, time):
        """Whether the Owner line of the feature issue names the agents' bot at time, read from the body's edit
        history; now for time None."""
        if time is None:
            return self.own(tracking.owner_of(issue.body))
        if issue.key not in self.histories:
            self.histories[issue.key] = self.session.body_edits(issue.repo, issue.number, self.since)
        return self.own(tracking.owner_of(body_at(*self.histories[issue.key], time)))

    def feature(self, details):
        """The Details of details' feature issue: itself for a core author's feature issue, a PR's by its
        Closes or Feature line; None for none."""
        if details.key not in self.feature_issues:
            if details.kind == "issue":
                feature = details if tracking.title_branch(details.title) is not None \
                    and self.trusted(details, details.author) else None
            else:
                feature = tracking.pull_feature(self.session, details)
            self.feature_issues[details.key] = feature
        return self.feature_issues[details.key]

    def based(self, repo):
        """A feature issue's key -> the Details of repo's open feature issues whose Base lines name it, read
        once per lists."""
        if repo.lower() not in self.bases:
            issues, children = tracking.Issues(Listed(self.session, repo), [repo]), collections.defaultdict(list)
            for feature in issues.features():
                try:
                    named = tracking.base_named(issues, feature)
                except workspace.Failure:
                    continue
                except provider.HostError as error:
                    if error.status not in epic.GONE:
                        raise
                    continue
                if named is not None and named[1] is not None:
                    children[named[1].key].append(feature)
            self.bases[repo.lower()] = children
        return self.bases[repo.lower()]

    def made(self, details, lower, upper):
        """(what, actor, time) of each of the item's events dated from lower to upper making a change."""
        changes = [(event_change(event, self.assigned(details)), event.actor, event.time)
                   for event in self.session.events(details.repo, details.number) if lower <= event.time < upper]
        return [change for change in changes if change[0]]

    def by(self, details, what, writer, time):
        """(what, writer, time), what naming writer with its trust level where it is a bot or
        outside the core trust level."""
        if writer is None or not is_bot(writer) and self.trusted(details, writer):
            return what, writer, time
        return f"{what} by {self.writer(details, writer)}", writer, time

    def writer(self, details, login):
        """`<login> (<trust level>)` of the writer of a change to details, a human opener's trust level from its
        association on the item."""
        opener = not is_bot(login) and login.lower() == details.author.lower()
        return self.named(details, login, details.association if opener else "")

    @functools.cached_property
    def bot(self):
        """The agents' bot login, lowered; None without the app."""
        return self.session.tokens.bot().lower() if self.session.app() else None

    def own(self, writer):
        """Whether writer is the agents' bot."""
        return writer is not None and self.bot is not None and writer.lower() == self.bot

    def settle(self, details, checks, before, upper, lines, lower=None):
        """checks as kept: a finish dated at or after upper kept pending, for the next lists.
        Appends the line of checks that finished since before, or at or after lower."""
        if checks.verdict == "pending" or checks.finished >= upper:
            return replace(checks, verdict="pending")
        if ((before is not None and (before.verdict == "pending" or before.head != checks.head)) or (
                lower is not None and checks.finished >= lower)) and self.counted(details, checks):
            lines.append(self.checks_line(details, checks))
        return checks

    def counted(self, details, checks):
        """Whether the PR's finished Checks count: another bot's push counts only on a PR --pr names and a PR
        of a feature owned, or the base of one owned, when the checks finished."""
        if self.bot is None or any(target.prs is not None and details.number in target.prs
                                   and target.repo.lower() == details.repo.lower() for target in self.targets):
            return True
        key = (details.repo.lower(), checks.head)
        if key not in self.pushers:
            data = self.session.get(self.session.host.commit_url(details.repo, checks.head))[0]
            self.pushers[key] = ((data.get("author") if isinstance(data, dict) else None) or {}).get("login")
        return not self.peer(details, self.pushers[key]) or self.followed(details, checks.finished or None)

    def checks_line(self, details, checks):
        """The line of finished checks: each job's result, counts for a PR whose opener is outside the core
        trust level or whose head is another repo's."""
        trusted = self.trusted(details, details.author) and not details.fork
        if not checks.runs or trusted:
            jobs = checks.described(shown=trusted)
        else:
            counts = collections.Counter(run.result for run in checks.runs)
            jobs = ", ".join(f"{count} {result}" for result, count in sorted(counts.items()))
        return self.line(details, f"checks {checks.verdict} ({jobs})")

    def poll(self):
        """Takes every repo's list of the items stamped since the last lists, then the lines of
        their changes and of the checks pending before; updates the targets once every read
        succeeds, each compared item of the start taking its state and assignees as its start state."""
        session, self.bases, self.feature_issues, self.histories = self.session, {}, {}, {}
        listed = [(target, *session.stamped(target.repo, self.window)) for target in self.targets]
        upper = min(self.host_time(at) for _, _, at in listed)
        lines, kept = [], []
        for target, stamped, _ in listed:
            start, advanced = dict(target.start), dict(target.advanced)
            latest, checks = dict(target.latest), dict(target.checks)
            numbers = {details.number for details, _ in stamped}
            for details, stamp in sorted(stamped, key=lambda pair: pair[0].number):
                if not target.scoped(details):
                    if details.number in target.features:
                        lines += self.handoff(details, upper)
                    continue
                details = self.completed(details)
                late = target.late if details.number in target.start else None
                if stamp >= upper:
                    # The list may hold a change dated after upper; the next lists hold the item.
                    lines += self.examine(target, details, upper, events=True, lower=late)
                    continue
                lines += self.examine(target, details, upper, lower=late)
                if details.number in start:
                    start[details.number] = replace(start[details.number], state=details.state,
                                                    assignees=details.assignees)
                    advanced[details.number] = upper
                latest.pop(details.number, None)
                before = checks.pop(details.number, None)
                if details.kind == "pr" and details.state in ("open", "draft"):
                    latest[details.number] = details
                    checks[details.number] = self.settle(
                        details, session.checks(target.repo, details), before, upper, lines)
            for number, details in latest.items():
                if checks[number].verdict == "pending" and number not in numbers:
                    found = session.checks(target.repo, details)
                    if found.verdict != "pending":
                        # A push the lists lag leaves the stored head superseded; judge the current one.
                        details = self.completed(details)
                        latest[number] = details
                        if details.sha != found.head:
                            found = session.checks(target.repo, details)
                    checks[number] = self.settle(details, found, checks[number], upper, lines)
            kept.append((target, start, advanced, latest, checks))
        for target, start, advanced, latest, checks in kept:
            target.start, target.advanced, target.latest, target.checks = start, advanced, latest, checks
            target.late = None
        self.window = upper
        return lines


def targets_of(prs, repo_option, cwd, err):
    """(host, Target) of each repo to watch; notes each repo skipped on err."""
    if prs:
        named = collections.OrderedDict()
        for text in prs:
            host, repo, number = items.resolve(text, repo_option, cwd)
            named.setdefault((host, repo.lower()), (repo, set()))[1].add(number)
        return [(host, Target(repo, numbers)) for (host, _), (repo, numbers) in named.items()]
    if repo_option is not None:
        if not items.REPO.fullmatch(repo_option):
            raise Failure(f"-R takes <owner>/<repo>: {repo_option!r}")
        return [(provider.PROVIDERS[0], Target(repo_option, None))]
    held = layout.find_workspace(Path(cwd))
    if held is not None:
        try:
            origins = [(name, config.origin(entry)) for name, entry in config.load_workspace(held).repos.items()]
        except config.ConfigError as error:
            raise Failure(str(error)) from None
    else:
        root = layout.checkout_root(Path(cwd))
        if root is None:
            raise Failure("watches the repos of a workspace or a checkout; run in one, or pass -R <owner>/<repo>")
        origins = [(root.name, provider.origin_url(root))]
    out = []
    for name, url in origins:
        host, repo = provider.provider(url)
        if host is None:
            print(f"epc watch: skipped {name}: its origin, {url or 'unset'}, is on a host epc has no provider for",
                  file=err)
        else:
            out.append((host, Target(repo, None)))
    return out


def run_sync(cwd):
    """Runs epc sync in the workspace holding cwd, refusing a git below config.GIT_FLOOR first; none
    outside one."""
    if layout.find_workspace(Path(cwd)) is not None:
        config.require_git()
        from epicycle import sync
        sync.sync(cwd)


def main(prs=(), repo_option=None, since=None, cwd=".", out=sys.stdout, err=sys.stderr, sleep=time.sleep,
         clock=time.monotonic, schedule=interval, synced=run_sync):
    """Watches until a change, printing a line per change, running synced(cwd) after a merge, then
    printing the time a following watch resumes from; since is in the host's format. The exit
    status."""
    began, session = clock(), None

    def attempt(action, *args):
        """action(*args), retried through network errors, server errors and rate limits."""
        noted = False
        while True:
            try:
                return action(*args)
            except provider.HostError as error:
                if error.status == 200 or (error.status is not None
                                           and session.host.refused(error.status, error.headers)):
                    raise
                if not noted:
                    print(f"epc watch: retrying after {error}", file=err)
                    noted = True
                sleep(schedule(clock() - began))

    try:
        found = targets_of(prs, repo_option, cwd, err)
        if not found:
            raise Failure("no repo left to watch; run in a workspace holding a GitHub repo, or pass -R <owner>/<repo>")
        session = provider.session_of(found[0][0], cwd)
        watch = Watch(session, since)
        for _, target in found:
            try:
                attempt(watch.snapshot, target)
            except provider.HostError as error:
                if prs:
                    raise
                print(f"epc watch: skipped {target.repo}: {error}", file=err)
                continue
            watch.targets.append(target)
        if not watch.targets:
            raise Failure("no repo left to watch; check the token's access to the repos above")
        attempt(watch.note_features)
        lines = attempt(watch.begin)
        while not lines:
            sleep(schedule(clock() - began))
            lines = attempt(watch.poll)
    except (Failure, items.Failure, provider.HostError) as error:
        print(f"epc watch: {error}", file=err)
        return 1
    for line in lines:
        print(line, file=out)
    if watch.merged:
        out.flush()
        try:
            synced(cwd)
        except (workspace.Failure, config.ConfigError, layout.LayoutError, launcher.Failure) as error:
            print(f"epc sync: {error}", file=err)
        sys.stdout.flush()
    print(f"since {watch.window}", file=out)
    return 0
