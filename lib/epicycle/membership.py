"""Which PRs belong to a feature issue."""

from __future__ import annotations

from . import fields
from . import provider

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import TypeVar

    R = TypeVar("R", str, None)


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
    """(owner/repo, number) of the issue the PR's Closes line names, else None."""
    named = fields.closes_in(pull.body.split("\n")[0])
    return reference(named, pull.repo) if named else None


def ours(session: provider.Session, pull: provider.Details) -> bool:
    """Whether a core author opened pull from a branch of its own repo:
    a fork names its branches as it likes."""
    return not pull.fork and session.trusted(pull.repo, pull.author)


def belongs(session: provider.Session, pull: provider.Details, issue: provider.Details) -> bool:
    """Whether pull, a PR of the branch issue names, is one of issue's:
    it was open at some time while issue was."""
    return (
        pull.repo.lower() == issue.repo.lower()
        and (not issue.closed or pull.created < issue.closed)
        and (not pull.closed or issue.created < pull.closed)
        and ours(session, pull)
    )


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
