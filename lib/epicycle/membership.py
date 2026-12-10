"""Which PRs belong to a feature issue: a PR's `- Feature:` line and the items names refer to.

A PR of the branch's head in its own repo by a trusted author belongs to the open feature while it
is open, and where its `- Feature:` line names the issue. Where that line is hidden (a private
issue, a public repo), a merged PR opened no earlier than the issue, or one the issue's `- Change:`
line names, belongs to it. A change's PR, its branch's before the branch has an issue, is its open
PR by a trusted author, or a closed or merged one whose head is still the branch's head: a reused
branch name gets a new PR.

Usage: belongs(session, pull, issue); change_pull(session, pulls, head); feature_named(pull);
       recorded(pull, issue); names_change(text, repo, pull); reference(text, repo); key(ref).

Environment: those of epicycle.provider.
"""

import re

from . import body, provider

# A PR body's line naming its feature issue.
FEATURE_LINE = re.compile(r"\s*-\s+Feature:\s*(\S+).*")
# A feature issue's line naming a PR whose Feature line is hidden, epc's own included.
CHANGE_LINE = re.compile(r"\s*-\s+Change:\s*(\S+).*")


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
    """(owner/repo, number) of the issue the PR's Feature line names; None without one."""
    for line in pull.body.replace("\r\n", "\n").split("\n"):
        match = FEATURE_LINE.fullmatch(line)
        if match:
            return reference(match.group(1), pull.repo)
    return None


def names_change(text, repo, pull):
    """Whether a Change line of text, an issue body of repo, names pull."""
    lines = body.lines_of(text)[0]
    for index in body.unfenced(lines):
        match = CHANGE_LINE.fullmatch(lines[index])
        ref = match and reference(match.group(1), repo)
        if ref and key(ref) == pull.key:
            return True
    return False


def recorded(pull, issue):
    """Whether pull opened no earlier than issue or a Change line of issue names it."""
    return pull.created >= issue.created or names_change(issue.body, issue.repo, pull)


def belongs(session, pull, issue):
    """Whether the PR of the head of issue's branch, by a trusted author, belongs to issue: open
    while issue is; its Feature line naming issue; or, where the line is hidden, merged and
    recorded."""
    if pull.state in ("open", "draft"):
        return issue.state == "open" and session.trusted_open(pull)
    if not session.trusted(pull.repo, pull.author):
        return False
    named = feature_named(pull)
    if named is not None:
        return key(named) == issue.key
    return (pull.state == "merged" and session.public(pull.repo) and not session.public(issue.repo)
            and recorded(pull, issue))


def change_pull(session, pulls, head):
    """The change's PR among pulls, the PRs of its branch's head, head the branch's head commit;
    None."""
    return next((pull for pull in pulls if session.trusted(pull.repo, pull.author)
                 and (pull.state in ("open", "draft") or pull.sha == head)), None)
