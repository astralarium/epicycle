"""Finds epics, and the branch and PRs of a feature issue."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from epicycle import body
from epicycle import config
from epicycle import fields
from epicycle import items
from epicycle import provider
from epicycle.membership import belongs
from epicycle.membership import key
from epicycle.membership import reference

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Iterator

# A code span without a `/` names no branch.
FEATURE_TITLE = re.compile(r"`([^`]*/[^`]*)`:")
# Host statuses of a missing item.
GONE = (404, 410)


def epics_named(description: str) -> list[tuple[str, int]]:
    """Returns (owner/repo, number) of each epic the description names."""
    found = map(fields.milestone_epic_in, body.lines_of(description)[0])
    refs = (reference(named, None) for named in found if named)
    return [(repo, number) for repo, number in filter(None, refs) if repo]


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
            if head is not None and pull.head == head and belongs(session, pull, issue)
        ),
        key=lambda pull: pull.number,
    )


def feature_pulls(session: provider.Session, issue: provider.Details) -> list[provider.Details]:
    head = feature_head(session, issue)
    return [] if head is None else claims(session, issue, session.head_pulls(issue.repo, head))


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
