"""Which PRs belong to a feature issue."""

from __future__ import annotations

from . import provider

TYPE_CHECKING = False
if TYPE_CHECKING:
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


def ours(session: provider.Session, pull: provider.Details) -> bool:
    """Whether a core author opened pull from a branch of its own repo:
    a fork names its branches as it likes."""
    return not pull.fork and session.trusted(pull.repo, pull.author)


def belongs(session: provider.Session, pull: provider.Details, issue: provider.Details) -> bool:
    """Whether pull, a PR of the branch issue names, is one of issue's:
    it was open at some time while issue was.
    An upstream PR, one of another repo as tracking.branch_pulls gives it,
    has the issue's repo as its head's."""
    own = issue.repo.lower()
    return (
        # A rename changes the names of a repo's own PR; fork tells its head apart.
        (pull.repo.lower() == own or pull.head_repo.lower() == own)
        and (not issue.closed or pull.created < issue.closed)
        and (not pull.closed or issue.created < pull.closed)
        and not pull.fork
        and session.trusted(issue.repo, pull.author)
    )
