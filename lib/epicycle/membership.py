"""Which PRs belong to a feature issue."""

from __future__ import annotations

import re

from . import provider

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import TypeVar

    R = TypeVar("R", str, None)

CLOSES_LINE = re.compile(r"- Closes (#[0-9]+)")
FEATURE_LINE = re.compile(r"\s*-\s+Feature:\s*(\S+).*")


def reference(text: str, repo: R) -> tuple[str | R, int] | None:
    """(owner/repo, number) of an item name; a bare number belongs to repo.
    None for other text."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError:
        return None
    return named or repo, number


def key(ref: tuple[str, int]) -> tuple[str, int]:
    return ref[0].lower(), ref[1]


def feature_named(pull: provider.Details) -> tuple[str, int] | None:
    """(owner/repo, number) of the issue the PR's Closes line names, else its first Feature line;
    None for neither."""
    lines = pull.body.replace("\r\n", "\n").split("\n")
    match = CLOSES_LINE.fullmatch(lines[0].rstrip())
    if match:
        return reference(match.group(1), pull.repo)
    for line in lines:
        match = FEATURE_LINE.fullmatch(line)
        if match:
            return reference(match.group(1), pull.repo)
    return None


def belongs(session: provider.Session, pull: provider.Details, issue: provider.Details) -> bool:
    if pull.state in ("open", "draft"):
        return issue.state == "open" and session.trusted_open(pull)
    if not session.trusted(pull.repo, pull.author):
        return False
    named = feature_named(pull)
    return named is not None and key(named) == issue.key


def patch_pull(
    session: provider.Session, pulls: Iterable[provider.Details], head: str | None
) -> provider.Details | None:
    """A closed or merged PR counts only while its head is the branch's head,
    so a reused branch name gets a new PR."""
    return next(
        (
            pull
            for pull in pulls
            if session.trusted(pull.repo, pull.author)
            and (pull.state in ("open", "draft") or pull.sha == head)
        ),
        None,
    )
