"""Finds epics, and the branch and PRs of a feature issue."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from epicycle import config
from epicycle import items
from epicycle import provider
from epicycle.membership import belongs

if TYPE_CHECKING:
    from collections.abc import Iterable

# The <type> of a feature's branch `<type>/<slug>`, which tells it from a lasting branch.
BRANCH_TYPES = (
    "feat",
    "fix",
    "perf",
    "refactor",
    "test",
    "docs",
    "build",
    "ci",
    "chore",
    "style",
    "revert",
)
TYPES = f"one of {', '.join(BRANCH_TYPES)}"
# A branch type, then parts that layout.folder gives a folder.
# The type tells a branch from most paths, and not from one such as `docs/setup.md`.
FEATURE_TITLE = re.compile(rf"`((?:{'|'.join(BRANCH_TYPES)})(?:/(?!\.\.?[/`])[^`/]+)+)`:")
# Host statuses of an item that the repo does not have: missing, or transferred away.
GONE = (provider.TRANSFERRED, 404, 410)


def subs_of(session: provider.Session, issue: provider.Details) -> list[provider.Details]:
    """The sub-issues of the epic issue, in their order; none for an issue that is no epic.
    An epic is an issue by a core author, itself no feature, with a feature among its sub-issues."""
    if (
        not issue.subs
        or FEATURE_TITLE.match(issue.title)
        or not session.trusted(issue.repo, issue.author)
    ):
        return []
    subs = session.sub_issues(issue.repo, issue.number)
    return subs if any(FEATURE_TITLE.match(sub.title) for sub in subs) else []


def feature_head(session: provider.Session, issue: provider.Details) -> str | None:
    """The branch a feature issue's title names;
    None for another issue or one by an author outside the core."""
    match = FEATURE_TITLE.match(issue.title)
    if not match or not session.trusted(issue.repo, issue.author):
        return None
    return match.group(1)


def completed(
    session: provider.Session, subs: Iterable[provider.Details]
) -> list[provider.Details]:
    """The features by core authors among subs that closed as completed,
    also one whose title lost its branch."""
    from epicycle import tracking

    return [
        sub
        for sub in subs
        if sub.state != "open"
        and not sub.dropped
        and tracking.is_feature(sub)
        and session.trusted(sub.repo, sub.author)
    ]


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


def epic_issue(session: provider.Session, repo: str, number: int) -> provider.Details:
    """The issue a feature can join, with or without sub-issues.
    Refuses a PR, an issue opened by an author outside the core trust level and a feature."""
    epic = session.details(repo, number)
    if epic.kind != "issue":
        raise items.Failure(f"{epic.reference} is a PR; name an issue as the epic")
    if not session.trusted(repo, epic.author):
        raise items.Failure(
            f"{epic.reference} {epic.kind} {epic.state} {epic.author}: opened by an author "
            "outside the core trust level; name an issue you or a writer opened as the epic"
        )
    if FEATURE_TITLE.match(epic.title):
        raise items.Failure(f"{epic.reference} is a feature; name another issue as the epic")
    return epic


def workspace_repos(root: str | Path | None, host: provider.GitHub) -> list[str]:
    return [repo for repo in (workspace_names(root, host) or {}).values() if repo]


def workspace_names(root: str | Path | None, host: provider.GitHub) -> dict[str, str | None] | None:
    """Returns name -> owner/repo, None for a repo on another host; None outside a workspace."""
    if root is None:
        return None
    found = (
        (name, provider.provider(config.origin(entry)))
        for name, entry in config.load_workspace(root).repos.items()
    )
    return {name: served[1] if served[0] is host else None for name, served in found}
