"""Refreshes an epic issue's Open PRs, Needs attention and Open items lists."""

from __future__ import annotations

import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from typing import TextIO

from epicycle import body
from epicycle import config
from epicycle import fields
from epicycle import items
from epicycle import layout
from epicycle import orchestrator
from epicycle import provider
from epicycle.membership import belongs
from epicycle.membership import feature_named
from epicycle.membership import key
from epicycle.membership import reference

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Iterator
    from collections.abc import Sequence

MARKER = "<!-- epc-lists -->"
# A code span without a `/` names no branch.
FEATURE_TITLE = re.compile(r"`([^`]*/[^`]*)`:")
# Host statuses of a missing item.
GONE = (404, 410)
STARTED = ("In progress", "In review", "Done")
OPEN = ("open", "draft")
EMPTY_PULLS = "None open."
ENDED = ("Done", "Not planned", "Duplicate")
# A list line a refresh writes under Needs attention.
LISTED = re.compile(r"- (?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+\s*")


def epics_named(description: str) -> list[tuple[str, int]]:
    """Returns (owner/repo, number) of each epic the description names."""
    found = map(fields.milestone_epic_in, body.lines_of(description)[0])
    refs = (reference(named, None) for named in found if named)
    return [(repo, number) for repo, number in filter(None, refs) if repo]


def pull_lines(session: provider.Session, pull: provider.Details) -> list[tuple[str, int]]:
    """Returns (owner/repo, number) per Epic line.
    Empty unless a core author opened the PR from a branch of its own repo."""
    if pull.kind != "pr" or pull.fork or not session.trusted(pull.repo, pull.author):
        return []
    lines = body.lines_of(pull.body)[0]
    found = (fields.epic_in(lines[index]) for index in body.preamble(lines))
    return [ref for ref in (reference(named, pull.repo) for named in found if named) if ref]


def milestone_epics(session: provider.Session, repos: Iterable[str]) -> Iterator[tuple[str, int]]:
    """Yields lazily, repo by repo, so a lookup stops at the first repo naming the key.
    A repo the host cannot find names no epic."""
    for repo in {repo.lower(): repo for repo in repos}.values():
        try:
            milestones = session.milestones(repo, "open")
        except provider.HostError as error:
            if error.status not in GONE:
                raise
            continue
        for milestone in milestones:
            yield from map(key, epics_named(milestone.description))


def pull_epics(session: provider.Session, pull: provider.Details) -> list[tuple[str, int]]:
    refs = pull_lines(session, pull)
    if not refs:
        return []
    named = set(milestone_epics(session, [pull.repo, *(ref[0] for ref in refs)]))
    return [ref for ref in refs if key(ref) in named]


def names_epic(session: provider.Session, pull: provider.Details, epic: provider.Details) -> bool:
    return epic.key in map(key, pull_lines(session, pull))


def refused(epic: provider.Details, verb: str, error: provider.HostError) -> items.Failure:
    return items.Failure(
        f"{epic.reference}: the host refused to {verb} it: {error}; "
        f"run `epc epic refresh {epic.reference}` again"
    )


def start(
    session: provider.Session,
    epic: provider.Details,
    subs: list[provider.Details],
    out: TextIO = sys.stdout,
) -> None:
    """Prints a reopen.
    Raises items.Failure for a refused reopen."""
    if epic.status == "Done":
        try:
            started = session.reopen(epic, "In progress")
        except provider.HostError as error:
            raise refused(epic, "reopen", error) from None
        if epic.state == "closed":
            print(f"{epic.reference} reopened: a feature of it is open", file=out)
    else:
        started = session.advance(epic, "In progress") or epic.status == "In progress"
    if started:
        for sub in subs:
            if sub.status == "Backlog":
                session.advance(sub, "Todo")


def ended(subs: list[provider.Details], patches: Sequence[object]) -> bool:
    """Whether the features are over: each sub-issue ended, one merged and no patch is open."""
    return (
        bool(subs)
        and not patches
        and all(sub.status in ENDED for sub in subs)
        and any(sub.status == "Done" for sub in subs)
    )


def keeps_open(epic: provider.Details, others: Sequence[provider.Details]) -> bool:
    """Whether an epic whose features are over stays open. others: as for advance."""
    return bool(others) or bool(body.pending(epic.body))


def state_due(
    epic: provider.Details,
    subs: list[provider.Details],
    patches: Sequence[object],
    others: Sequence[provider.Details],
) -> bool:
    """Whether advance closes or reopens the epic. others: as for advance."""
    if not epic.status:
        return False
    if ended(subs, patches):
        return epic.state == "open" and not keeps_open(epic, others)
    started = bool(patches) or any(sub.status in STARTED for sub in subs)
    return started and epic.status == "Done" and epic.state == "closed"


def advance(
    session: provider.Session,
    epic: provider.Details,
    subs: list[provider.Details],
    patches: Sequence[object],
    others: Sequence[provider.Details],
    out: TextIO = sys.stdout,
) -> None:
    """Closes an epic once its features are over, others,
    the open issues of its milestones beside them, is empty
    and the epic holds no unchecked item; else starts it.
    Raises items.Failure for a refused close or reopen."""
    if not epic.status:
        return
    if ended(subs, patches):
        if epic.state != "open":
            return
        if keeps_open(epic, others):
            start(session, epic, subs, out)
            return
        try:
            session.close_issue(epic.repo, epic.number)
        except provider.HostError as error:
            raise refused(epic, "close", error) from None
        print(f"{epic.reference} closed: its features merged", file=out)
    elif patches or any(sub.status in STARTED for sub in subs):
        start(session, epic, subs, out)


def feature_head(session: provider.Session, issue: provider.Details) -> str | None:
    """The branch a feature issue's title names;
    None for another issue or one by an author outside the core."""
    match = FEATURE_TITLE.match(issue.title)
    if not match or not session.trusted(issue.repo, issue.author):
        return None
    return match.group(1)


def claims(
    session: provider.Session, issue: provider.Details, pulls: Iterable[provider.Details]
) -> list[provider.Details]:
    """The PRs among pulls that belong to the feature issue, by number."""
    head = feature_head(session, issue)
    return sorted(
        (
            pull
            for pull in pulls
            if head is not None
            and pull.head == head
            and not pull.fork
            and belongs(session, pull, issue)
        ),
        key=lambda pull: pull.number,
    )


def feature_pulls(session: provider.Session, issue: provider.Details) -> list[provider.Details]:
    head = feature_head(session, issue)
    return [] if head is None else claims(session, issue, session.head_pulls(issue.repo, head))


def patches_of(
    session: provider.Session,
    epic: provider.Details,
    pulls: Iterable[provider.Details],
    claimed: set[tuple[str, int]],
) -> list[provider.Details]:
    """The PRs among pulls that no feature claimed and an Epic line names the epic for."""
    return [
        pull
        for pull in pulls
        if pull.key not in claimed
        and feature_named(pull) is None
        and names_epic(session, pull, epic)
    ]


def item_name(item: provider.Details, repo: str) -> str:
    return f"#{item.number}" if item.repo.lower() == repo.lower() else item.reference


def gather(
    session: provider.Session, epic: provider.Details, repos: Iterable[str]
) -> tuple[
    list[provider.Details], dict[tuple[str, int], list[provider.Details]], list[provider.Details]
]:
    """Returns (sub-issues, {sub key: its feature's PRs}, patch PRs).
    Patches: open PRs by a core author with an `Epic:` line naming the epic,
    belonging to no sub-issue."""
    subs = [sub for sub in session.sub_issues(epic.repo, epic.number) if sub.key != epic.key]
    pulls = {sub.key: feature_pulls(session, sub) for sub in subs}
    claimed = {pull.key for found in pulls.values() for pull in found}
    patches = []
    for repo in repos:
        patches += patches_of(session, epic, session.open_pulls(repo), claimed)
    return subs, pulls, patches


def ordered(
    session: provider.Session,
    pulls: dict[tuple[str, int], list[provider.Details]],
    subs: list[provider.Details],
    patches: list[provider.Details],
) -> list[provider.Details]:
    """The epic's open PRs and patches in merge order: the patches ahead of every feature,
    then for each sub-issue the open PRs of its feature and the patches that follow them.
    A patch follows a feature where its base, or that of the patches it stacks on,
    is the branch of a sub-issue that is open or holds an open PR.
    Patches sort by the numbers of their chains of bases, so each comes after the one it stacks on,
    except in a loop of bases."""
    opened = [[pull for pull in pulls[sub.key] if pull.state in OPEN] for sub in subs]
    features = {}
    for place, (sub, found) in enumerate(zip(subs, opened), 1):
        branch = feature_head(session, sub)
        if branch and (found or sub.state == "open"):
            features.setdefault((sub.repo.lower(), branch), place)
    stacked = {(patch.repo.lower(), patch.head): patch for patch in patches}
    chains = []
    for patch in patches:
        repo, base, chain = patch.repo.lower(), patch.base, [patch.number]
        while (below := stacked.get((repo, base))) and below.number not in chain:
            chain.insert(0, below.number)
            base = below.base
        chains.append((chain, features.get((repo, base), 0), patch))
    parts = [[], *opened]
    for _, place, patch in sorted(chains, key=lambda found: found[0]):
        parts[place].append(patch)
    return [pull for part in parts for pull in part]


def counted(repo: str, repos: Iterable[str]) -> list[str]:
    """The repos whose PRs and milestones an epic of repo counts: repo, then the rest of repos."""
    return [repo, *(other for other in repos if other.lower() != repo.lower())]


def own_needs(text: str) -> list[str]:
    """The lines of the Needs attention section of text that a refresh keeps:
    all but the listed lines and the line of an empty section."""
    lines = body.lines_of(text)[0]
    span = body.section(lines, body.NEEDS_ATTENTION)
    if span is None:
        return []
    free = set(body.unfenced(lines))
    out, dropped = [], False
    for index in range(span[0] + 1, span[1]):
        line = lines[index]
        if index in free and (LISTED.fullmatch(line) or body.EMPTY.fullmatch(line.rstrip())):
            dropped = True
            continue
        # The blank lines around a dropped line join.
        if dropped and not line.strip() and out and not out[-1].strip():
            continue
        dropped = dropped and not line.strip()
        out.append(line)
    return body.trimmed(out)


def milestones_of(
    epic: provider.Details,
    repos: Iterable[str],
    milestones: Callable[[str], list[provider.Milestone]],
) -> list[tuple[str, provider.Milestone]]:
    """(repo, milestone) of each milestone that names the epic, repo by repo.
    milestones: those of a repo, the closed ones included."""
    return [
        (repo, milestone)
        for repo in repos
        for milestone in milestones(repo)
        if epic.key in map(key, epics_named(milestone.description))
    ]


def other_issues(
    epic: provider.Details,
    subs: list[provider.Details],
    milestones: Iterable[tuple[str, provider.Milestone]],
    issues: Callable[[str, provider.Milestone], Iterable[provider.Details]],
) -> list[provider.Details]:
    """The open issues of the epic's milestones beside the epic and its sub-issues,
    milestone by milestone, by number.
    milestones: as milestones_of gives them; issues: the open issues of one."""
    listed = {epic.key, *(sub.key for sub in subs)}
    out = []
    for repo, milestone in milestones:
        for issue in sorted(issues(repo, milestone), key=lambda item: item.number):
            if issue.key not in listed:
                listed.add(issue.key)
                out.append(issue)
    return out


class Refresh:
    """The epic's Open PRs, Needs attention and Open items lists.
    Patches: open PRs by a core author with an `Epic:` line naming the epic,
    belonging to no sub-issue. others: as other_issues gives them.
    Needs attention: the epic's own lines, then each open sub-issue, other issue
    and draft PR that holds an unchecked item."""

    def __init__(
        self,
        session: provider.Session,
        epic: provider.Details,
        subs: list[provider.Details],
        found: dict[tuple[str, int], list[provider.Details]],
        patches: list[provider.Details],
        others: list[provider.Details],
    ) -> None:
        self.epic = epic
        self.sub_items, self.patches, self.others = subs, patches, others
        self.open_prs = ordered(session, found, subs, patches)
        self.waiting = [
            item
            for item in (
                *(sub for sub in subs if sub.state == "open"),
                *others,
                *(pull for pull in self.open_prs if pull.state == "draft"),
            )
            if body.pending(item.body)
        ]

    @classmethod
    def read(cls, session: provider.Session, epic: provider.Details, repos: list[str]) -> Refresh:
        """The lists the host calls for. repos: those whose PRs and milestones count.
        Refuses an issue no milestone of them names as its epic."""
        repos = counted(epic.repo, repos)
        milestones = milestones_of(epic, repos, session.milestones)
        if not milestones:
            raise Misdirected(
                f"{epic.reference}: no milestone in {', '.join(repos)} names it as its epic; "
                "name an epic, or run `epc repo add <url>` for the repo that holds its milestone"
            )
        subs, found, patches = gather(session, epic, repos)
        others = other_issues(
            epic,
            subs,
            milestones,
            lambda repo, milestone: session.milestone_issues(repo, milestone.number),
        )
        return cls(session, epic, subs, found, patches, others)

    def differs(self) -> bool:
        """Whether a refresh would change the epic's text."""
        return body.normalised(self.edit(self.epic.body)) != body.normalised(self.epic.body)

    def lines(self, found: Iterable[provider.Details]) -> list[str]:
        return ["- " + item_name(item, self.epic.repo) for item in found]

    def edit(self, text: str) -> str:
        """An empty list reads `None open.` or `Nothing open.`."""
        try:
            own = own_needs(body.marked(text, MARKER) or "")
            waiting = {item.key for item in self.waiting}
            lists = [
                "## Open PRs",
                "",
                *(self.lines(self.open_prs) or [EMPTY_PULLS]),
                "",
                f"## {body.NEEDS_ATTENTION}",
                "",
                *(body.blocks(own, self.lines(self.waiting)) or [body.EMPTY_AGAIN]),
                "",
                "## Open items",
                "",
                *(
                    self.lines(issue for issue in self.others if issue.key not in waiting)
                    or [body.EMPTY_AGAIN]
                ),
            ]
            return body.put_marked(text, MARKER, "\n".join(lists))
        except ValueError as error:
            raise items.Failure(f"{self.epic.reference}: {error}") from None


class Misdirected(items.Failure):
    """Refuses an item that is no epic; the message ends in the fix."""


def epic_issue(session: provider.Session, repo: str, number: int) -> provider.Details:
    """Refuses a PR, and an issue opened by an author outside the core trust level."""
    epic = session.details(repo, number)
    if epic.kind != "issue":
        raise Misdirected(
            f"{epic.reference} is a PR; an epic is an issue; name an issue as the epic"
        )
    if not session.trusted(repo, epic.author):
        raise Misdirected(
            f"{epic.reference} {epic.kind} {epic.state} {epic.author}: opened by an author "
            "outside the core trust level; name an issue you or a writer opened as the epic"
        )
    return epic


def unled(session: provider.Session, epic: provider.Details) -> str | None:
    """Why this orchestrator may not write the epic's text, naming the take;
    None where it leads the epic, and without the agents' app."""
    from epicycle import tracking

    if not session.app():
        return None
    if orchestrator.names(tracking.owner_of(epic.body)):
        return tracking.owned_body(session, epic)
    return (
        f"{epic.reference}: no orchestrator leads it; at the user's word run "
        f"`{tracking.lead_command(session, epic)}` in the lead's workspace"
    )


def take_lead(session: provider.Session, epic: provider.Details, out: TextIO) -> None:
    """Writes this orchestrator's name into the epic's Owner line.
    Refuses unless the line reads back with that name."""
    from epicycle import tracking

    assert session.tokens is not None
    if session.tokens.root is None:
        raise items.Failure(
            f"this folder is in no workspace, whose orchestrator would lead {epic.reference}; "
            f"run `{tracking.lead_command(session, epic)}` inside the lead's workspace"
        )
    wrote = session.edit_body(
        epic.repo,
        epic.number,
        lambda text: tracking.with_owner(text, tracking.claim_name(session)),
        claim=True,
    )
    held = tracking.owner_of(session.details(epic.repo, epic.number).body)
    if not orchestrator.same(held, tracking.own_name(session)):
        raise tracking.Owned(
            f"{held or 'no name'} stands in the Owner line of {epic.reference} after this "
            "command's write; leave the epic to its lead, or at the user's word run "
            f"`{tracking.lead_command(session, epic)}` again"
        )
    if wrote:
        print(f"{epic.reference} Owner: {held}", file=out)


def refresh(
    session: provider.Session,
    repo: str,
    number: int,
    repos: list[str],
    out: TextIO = sys.stdout,
    take: bool = False,
) -> bool:
    """Prints whether the lists changed.
    With the agents' app, an epic this orchestrator does not lead raises tracking.Owned,
    unless take makes it the lead first.
    Returns False after printing a refused close or reopen to stderr; the lists are written.
    repos: those whose PRs and milestones count.
    Holds the epic throughout, so a later refresh reads the host after an earlier one's writes."""
    from epicycle import tracking

    with provider.item_lock(f"{repo}#{number}"):
        epic = epic_issue(session, repo, number)
        lists = Refresh.read(session, epic, repos)
        if take and session.app():
            take_lead(session, epic, out)

        def edit(text: str) -> str:
            refusal = unled(session, replace(epic, body=text))
            if refusal:
                raise tracking.Owned(refusal)
            return lists.edit(text)

        written = session.edit_body(repo, number, edit)
        print(f"{epic.reference} {'refreshed' if written else 'already current'}", file=out)
        try:
            advance(session, epic, lists.sub_items, lists.patches, lists.others, out)
        except items.Failure as error:
            print(error, file=sys.stderr, flush=True)
            return False
    return True


def workspace_repos(root: str | Path | None, host: provider.GitHub) -> list[str]:
    return served_repos(workspace_names(root, host))


def served_repos(names: dict[str, str | None] | None) -> list[str]:
    return [repo for repo in (names or {}).values() if repo]


def workspace_names(root: str | Path | None, host: provider.GitHub) -> dict[str, str | None] | None:
    """Returns name -> owner/repo, None for a repo on another host; None outside a workspace."""
    if root is None:
        return None
    found = (
        (name, provider.provider(config.origin(entry)))
        for name, entry in config.load_workspace(root).repos.items()
    )
    return {name: served[1] if served[0] is host else None for name, served in found}


def main(
    text: str,
    repo_option: str | None = None,
    take: bool = False,
    cwd: str | Path = ".",
    out: TextIO = sys.stdout,
) -> int:
    host, repo, number = items.resolve(text, repo_option, cwd)
    try:
        session = provider.session_of(host, cwd)
        repos = workspace_repos(layout.find_workspace(Path(cwd)), host)
        done = refresh(session, repo, number, repos, out, take)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0 if done else 1


def stale(session: provider.Session, epic: provider.Details, repos: list[str]) -> bool:
    """Returns whether the lists differ from the host; writes nothing.
    repos: as for refresh."""
    return Refresh.read(session, epic, repos).differs()


def sync_host(session: provider.Session, repos: list[str], out: TextIO) -> list[str]:
    """Names each epic of the repos' open milestones whose lists differ, with its fix.
    With the agents' app, names an epic no orchestrator leads, and leaves out another's.
    Returns the failures."""
    from epicycle import tracking

    failed, epics = [], []
    for repo in repos:
        try:
            for milestone in session.milestones(repo, "open"):
                epics += [
                    ref
                    for ref in epics_named(milestone.description)
                    if key(ref) not in map(key, epics)
                ]
        except provider.HostError as error:
            failed.append(f"the milestones of {repo}: {error}; run `epc sync` again")
    for epic_repo, number in epics:
        rerun = f"epc epic refresh {epic_repo}#{number}"
        try:
            epic = epic_issue(session, epic_repo, number)
            refusal = unled(session, epic)
            if refusal:
                if not orchestrator.names(tracking.owner_of(epic.body)):
                    print(refusal, file=out, flush=True)
            elif stale(session, epic, repos):
                print(
                    f"{epic_repo}#{number}: its lists differ from the host's issues and PRs; run `{rerun}`",
                    file=out,
                    flush=True,
                )
        except provider.HostError as error:
            failed.append(f"{epic_repo}#{number}: {error}; run `{rerun}` again")
        except items.Failure as error:
            failed.append(str(error))
    return failed
