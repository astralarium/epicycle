# ty: ignore
# ruff: noqa: ANN001, ANN201
"""Which PRs belong to a feature issue."""

from __future__ import annotations

import re

from . import provider

CLOSES_LINE = re.compile(r"- Closes (#[0-9]+)")
FEATURE_LINE = re.compile(r"\s*-\s+Feature:\s*(\S+).*")


def reference(text, repo):
    """(owner/repo, number) of an item name; a bare number belongs to repo.
    None for other text."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError:
        return None
    return named or repo, number


def key(ref):
    return ref[0].lower(), ref[1]


def feature_named(pull):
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


def belongs(session, pull, issue):
    if pull.state in ("open", "draft"):
        return issue.state == "open" and session.trusted_open(pull)
    if not session.trusted(pull.repo, pull.author):
        return False
    named = feature_named(pull)
    return named is not None and key(named) == issue.key


def patch_pull(session, pulls, head):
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
