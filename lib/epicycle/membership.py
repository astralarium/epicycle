"""Which PRs belong to a feature issue: a PR's `- Closes #<n>` line and the items names refer to.

A feature is one repo: a PR of the branch's head in the issue's repo by a trusted author belongs to
the open feature while it is open; a closed PR belongs where its Closes line, the body's opening line
`- Closes #<n>`, or a `- Feature:` line of an older PR names the issue.
A patch's PR, its branch's before the branch has an issue, is its open PR by a trusted author, or
a closed or merged one whose head is still the branch's head: a reused branch name gets a new PR.

Usage: belongs(session, pull, issue); patch_pull(session, pulls, head); feature_named(pull);
       reference(text, repo); key(ref).

Environment: those of epicycle.provider.
"""

import re

from . import provider

# A PR body's opening line naming its feature issue, as epc writes it.
CLOSES_LINE = re.compile(r"- Closes (#[0-9]+)")
# An older PR body's line naming its feature issue.
FEATURE_LINE = re.compile(r"\s*-\s+Feature:\s*(\S+).*")


def reference(text, repo):
    """(owner/repo, number) of an item's name, a bare number of repo; None for other text."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError:
        return None
    return named or repo, number


def key(ref):
    return ref[0].lower(), ref[1]


def feature_named(pull):
    """(owner/repo, number) of the issue the PR's Closes line, else its first Feature line, names;
    None without one."""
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
    """Whether the PR of the head of issue's branch in issue's repo, by a trusted author, belongs to
    issue: open while issue is, or its Closes or Feature line naming issue."""
    if pull.state in ("open", "draft"):
        return issue.state == "open" and session.trusted_open(pull)
    if not session.trusted(pull.repo, pull.author):
        return False
    named = feature_named(pull)
    return named is not None and key(named) == issue.key


def patch_pull(session, pulls, head):
    """The patch's PR among pulls, the PRs of its branch's head, head the branch's head commit;
    None."""
    return next((pull for pull in pulls if session.trusted(pull.repo, pull.author)
                 and (pull.state in ("open", "draft") or pull.sha == head)), None)
