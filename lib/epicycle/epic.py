"""Refreshes an epic issue's Open PRs, Features and Open items lists."""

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
    from collections.abc import Iterable
    from collections.abc import Iterator
    from collections.abc import Sequence

MARKER = "<!-- epc-lists -->"
# A code span without a `/` names no branch.
FEATURE_TITLE = re.compile(r"`([^`]*/[^`]*)`:")
ENTRY = re.compile(r"[0-9]+\.\s+(.*)")
NESTED = re.compile(r"(\s+)-\s+(.*)")
HEAD_ITEM = re.compile(
    r"((?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+|https://\S+?/(?:pull|issues)/[0-9]+)"
    r"(?![\w#/])(.*)"
)
STATUS = re.compile(r"\s+ready(?:\s+after\s+\S+)?\s*")
# Host statuses of a missing item.
GONE = (404, 410)
# A Features entry: (in the finished block, issue or PR, head, nested lines, PRs to nest).
Entry = tuple[bool, "tuple[str, int] | None", str, list[str], "Sequence[tuple[str, int]]"]
STARTED = ("In progress", "In review", "Done")
OPEN = ("open", "draft")
EMPTY_PULLS = "None open."
ENDED = ("Done", "Not planned", "Duplicate")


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


def start(
    session: provider.Session,
    epic: provider.Details,
    subs: list[provider.Details],
    out: TextIO = sys.stdout,
) -> None:
    """Prints a reopen.
    A refused reopen retries at the next refresh."""
    if epic.status == "Done":
        try:
            started = session.reopen(epic, "In progress")
        except provider.HostError:
            return
        if epic.state == "closed":
            print(f"{epic.reference} reopened: a feature of it is open", file=out)
    else:
        started = session.advance(epic, "In progress") or epic.status == "In progress"
    if started:
        for sub in subs:
            if sub.status == "Backlog":
                session.advance(sub, "Todo")


def advance(
    session: provider.Session,
    epic: provider.Details,
    subs: list[provider.Details],
    patches: Sequence[tuple[str, int]],
    out: TextIO = sys.stdout,
) -> None:
    """Closes an epic once each sub-issue ended, one merged and no patch is open; else starts it.
    A refused close retries at the next refresh."""
    if not epic.status:
        return
    if (
        subs
        and not patches
        and all(sub.status in ENDED for sub in subs)
        and any(sub.status == "Done" for sub in subs)
    ):
        if epic.state == "open":
            try:
                session.close_issue(epic.repo, epic.number)
            except provider.HostError:
                return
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


def listable(session: provider.Session, repo: str, other: str) -> bool:
    """Whether a list of repo's epic names an item of other:
    a public epic lists no item of a private repo."""
    return not session.public(repo) or session.public(other)


def item_name(item: provider.Details, repo: str) -> str:
    return f"#{item.number}" if item.repo.lower() == repo.lower() else item.reference


def open_pr_lines(
    session: provider.Session, epic: provider.Details, pulls: Iterable[provider.Details]
) -> list[str]:
    """The Open PRs list of the epic's open PRs in merge order."""
    return [item_name(pull, epic.repo) for pull in pulls if listable(session, epic.repo, pull.repo)]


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


class Refresh:
    """The epic's Open PRs, Features and Open items lists.
    Patches: open PRs by a core author with an `Epic:` line naming the epic,
    belonging to no sub-issue.
    A public epic lists no item of a private repo.
    named: whether a milestone, open or closed, names the epic."""

    def __init__(self, session: provider.Session, epic: provider.Details, repos: list[str]) -> None:
        repos = counted(epic.repo, repos)
        self.session, self.epic, self.notes = session, epic, []
        self.public = session.public(epic.repo)
        self.known = {}
        subs, found, patches = gather(session, epic, repos)
        self.subs, self.sub_items = [sub.key for sub in subs], subs
        self.pulls = {sub.key: [pull.key for pull in found[sub.key]] for sub in subs}
        for pulls in found.values():
            self.remember(pulls)
        self.remember(subs)
        listed = {epic.key, *self.subs}
        self.claimed = {pull for pulls in self.pulls.values() for pull in pulls}
        self.patches = [pull.key for pull in patches]
        self.remember(patches)
        self.open_prs = [pull.key for pull in ordered(session, found, subs, patches)]
        self.open_items, self.named = [], False
        for repo in repos:
            for milestone in session.milestones(repo):
                if epic.key not in map(key, epics_named(milestone.description)):
                    continue
                self.named = True
                for issue in sorted(
                    session.milestone_issues(repo, milestone.number), key=lambda item: item.number
                ):
                    if issue.key not in listed:
                        listed.add(issue.key)
                        self.open_items.append(issue.key)
                        self.remember([issue])

    def remember(self, found: Iterable[provider.Details]) -> None:
        for item in found:
            self.known[item.key] = item

    def item(self, ref: tuple[str, int]) -> provider.Details | None:
        """None where the host lacks the item."""
        if key(ref) not in self.known:
            try:
                self.known[key(ref)] = self.session.details(*ref)
            except provider.HostError as error:
                if error.status not in GONE:
                    raise
                self.known[key(ref)] = None
        return self.known[key(ref)]

    def held_item(self, ref: tuple[str, int]) -> provider.Details:
        """item for a ref the host is known to hold."""
        found = self.item(ref)
        assert found is not None
        return found

    def note(self, ref: tuple[str, int], why: str) -> None:
        name = self.known[key(ref)].reference if self.known.get(key(ref)) else f"{ref[0]}#{ref[1]}"
        note = f"{name} left out of {self.epic.reference}: {why}"
        if note not in self.notes:
            self.notes.append(note)

    def shown(self, ref: tuple[str, int]) -> bool:
        """Notes each item left out."""
        if listable(self.session, self.epic.repo, ref[0]):
            return True
        self.note(ref, "an issue or PR of a private repo in a public issue")
        return False

    def line(self, ref: tuple[str, int], rest: str = "") -> str:
        item = self.held_item(ref)
        return item_name(item, self.epic.repo) + rest

    def nested(
        self, lines: Iterable[str], width: int, added: Iterable[tuple[str, int]] = ()
    ) -> list[str]:
        out, held = [], set()
        for line in lines:
            match = NESTED.fullmatch(line)
            named = match and HEAD_ITEM.fullmatch(match.group(2).strip())
            ref = (
                named
                and (not named.group(2) or STATUS.fullmatch(named.group(2)))
                and reference(named.group(1), self.epic.repo)
            )
            if not ref or self.item(ref) is None:
                out.append(line)
            elif key(ref) not in held:
                held.add(key(ref))
                if self.shown(ref):
                    out.append(" " * width + "- " + self.line(ref))
        for ref in added:
            if key(ref) not in held and self.shown(ref):
                held.add(key(ref))
                out.append(" " * width + "- " + self.line(ref))
        return out

    def nested_pull(self, lines: Iterable[str]) -> tuple[str, int] | None:
        """Returns the first PR a nested line names, else None."""
        for line in lines:
            match = NESTED.fullmatch(line)
            named = match and HEAD_ITEM.fullmatch(match.group(2).strip())
            ref = (
                named
                and (not named.group(2) or STATUS.fullmatch(named.group(2)))
                and reference(named.group(1), self.epic.repo)
            )
            found = ref and self.item(ref)
            if found and found.kind == "pr":
                return ref
        return None

    def dropped(self, ref: tuple[str, int]) -> bool:
        """Notes why a listed PR leaves the list; False where it stays as a patch."""
        found = self.item(ref)
        if found is not None and found.kind == "pr" and names_epic(self.session, found, self.epic):
            return False
        if found is not None and found.kind == "pr" and found.fork:
            self.note(ref, "a fork's PR")
        elif (
            found is not None
            and found.kind == "pr"
            and not self.session.trusted(found.repo, found.author)
        ):
            self.note(ref, "a PR by an author outside the core trust level")
        elif found is not None and found.kind == "pr":
            self.note(ref, "a PR with no Epic line naming the epic")
        else:
            self.note(ref, "no longer a sub-issue")
        return True

    def features(self, text: str) -> list[str]:
        """The open entries, then the finished ones in a collapsed block.
        An entry is finished once its feature issue closed or its patch's PR closed or merged.
        A listed patch keeps its place among the open entries; a new one goes after them.
        The finished block keeps its order; a newly finished entry goes last.
        A patch reads as its branch with its PR nested.
        An entry naming a branch, not an issue, keeps its lines.
        An entry with no item the host answers for stays in its part."""
        held: list[Entry] = []
        listed = set()
        for filed, head, lines in entries(text):
            match = HEAD_ITEM.match(head)
            ref = match and reference(match.group(1), self.epic.repo)
            if not ref:
                pull = self.nested_pull(lines)
                if pull is not None:
                    listed.add(key(pull))
                    if key(pull) in self.claimed:
                        self.note(pull, "listed under its feature issue")
                        continue
                    if not self.shown(pull):
                        continue
                held.append((filed, pull, head, lines, ()))
            elif key(ref) not in listed:
                listed.add(key(ref))
                rest = match.group(2).rstrip()
                if key(ref) in self.claimed:
                    self.note(ref, "listed under its feature issue")
                if key(ref) in self.subs:
                    if self.shown(ref):
                        pulls = self.pulls[key(ref)]
                        held.append((filed, key(ref), self.line(ref, rest), lines, pulls))
                elif key(ref) not in self.claimed and not self.dropped(ref) and self.shown(ref):
                    found = self.held_item(ref)
                    if (not rest or STATUS.fullmatch(rest)) and found.head:
                        head, lines = f"`{found.head}`", [f"   - {self.line(ref)}", *lines]
                    held.append((filed, ref, head, lines, ()))
        for ref in self.subs:
            if ref not in listed and self.shown(ref):
                held.append((False, ref, self.line(ref), [], self.pulls[ref]))
        opened, finished = [], []
        for entry in held:
            done = self.held_item(entry[1]).state not in OPEN if entry[1] else entry[0]
            (finished if done else opened).append(entry)
        placed = sorted(
            (entry for entry in opened if entry[1] in self.subs),
            key=lambda entry: self.subs.index(entry[1]),
        )
        for place, entry in enumerate(opened):
            if entry[1] not in self.subs:
                placed.insert(place, entry)
        for ref in self.patches:
            if ref not in listed and self.shown(ref):
                placed.append((False, ref, f"`{self.held_item(ref).head}`", [], [ref]))
        finished.sort(key=lambda entry: not entry[0])
        out = self.numbered(placed)
        if not finished:
            return out or [body.EMPTY_LIST]
        return [
            *(out or [body.EMPTY_AGAIN]),
            "",
            f"<details><summary>Finished: {len(finished)}</summary>",
            "",
            *self.numbered(finished),
            "",
            "</details>",
        ]

    def numbered(self, held: Iterable[Entry]) -> list[str]:
        out = []
        for ordinal, (_, _, head, lines, added) in enumerate(held, 1):
            out += [f"{ordinal}. {head}", *self.nested(lines, len(f"{ordinal}. "), added)]
        return out

    def edit(self, text: str) -> str:
        """An empty list reads `None open.`, `Nothing yet.` or `Nothing open.`."""
        try:
            inside = body.marked(text, MARKER) or ""
            features = self.features(inside)
            opened = ["- " + self.line(ref) for ref in self.open_items if self.shown(ref)]
            pulls = ["- " + self.line(ref) for ref in self.open_prs if self.shown(ref)]
            lists = [
                "## Open PRs",
                "",
                *(pulls or [EMPTY_PULLS]),
                "",
                "## Features",
                "",
                *features,
                "",
                "## Open items",
                "",
                *(opened or [body.EMPTY_AGAIN]),
            ]
            return body.put_marked(text, MARKER, "\n".join(body.trimmed(lists)))
        except ValueError as error:
            raise items.Failure(f"{self.epic.reference}: {error}") from None


def entries(text: str) -> list[tuple[bool, str, list[str]]]:
    """Returns (finished, head, nested lines) of each Features entry, open and finished.
    finished: the entry sits in the collapsed block."""
    out, inside, finished = [], False, False
    for line in text.replace("\r\n", "\n").split("\n"):
        if body.HEADING.match(line):
            inside, finished = line.lstrip("#").strip() == "Features", False
            continue
        if not inside:
            continue
        finished = finished or line.startswith("<details>")
        match = ENTRY.fullmatch(line)
        if match:
            out.append((finished, match.group(1).rstrip(), []))
        elif out and line.strip() and line[:1].isspace():
            out[-1][2].append(line.rstrip())
    return out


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
) -> None:
    """Prints whether the lists changed.
    With the agents' app, an epic this orchestrator does not lead raises tracking.Owned,
    unless take makes it the lead first.
    repos: those whose PRs and milestones count.
    Holds the epic throughout, so a later refresh reads the host after an earlier one's writes."""
    from epicycle import tracking

    with provider.item_lock(f"{repo}#{number}"):
        epic = epic_issue(session, repo, number)
        lists = Refresh(session, epic, repos)
        if not lists.named:
            raise Misdirected(
                f"{epic.reference}: no milestone in {', '.join(counted(repo, repos))} names it as "
                "its epic; name an epic, or run `epc repo add <url>` for the repo that holds its "
                "milestone"
            )
        if take and session.app():
            take_lead(session, epic, out)

        def edit(text: str) -> str:
            refusal = unled(session, replace(epic, body=text))
            if refusal:
                raise tracking.Owned(refusal)
            return lists.edit(text)

        written = session.edit_body(repo, number, edit)
        for note in lists.notes:
            print(note, file=out)
        print(f"{epic.reference} {'refreshed' if written else 'already current'}", file=out)
        advance(session, epic, lists.sub_items, lists.patches, out)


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
        session = provider.session_of(host)
        repos = workspace_repos(layout.find_workspace(Path(cwd)), host)
        refresh(session, repo, number, repos, out, take)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0


def stale(session: provider.Session, epic: provider.Details, repos: list[str]) -> bool:
    """Returns whether the lists differ from the host; writes nothing.
    repos: as for refresh."""
    lists = Refresh(session, epic, repos)
    return body.normalised(lists.edit(epic.body)) != body.normalised(epic.body)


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
