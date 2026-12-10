"""epc plan post: posts a plan's feature files as issues of an epic's repo, in the order given.

A file is its title line, a blank line, then its body. Each issue goes in the milestone whose
description names the epic, typed Feature where the repo offers it, the epic's last sub-issue or
ahead of --before. Its body's task ids N.<k> take its number; a later file's Base line naming its
branch takes `#<n>`. Each --close item closes as not planned, naming the posted issues, and leaves
the epic's sub-issues. It ends with epc epic refresh of the epic.

Usage: epc plan post <epic> [--before <item>] [--close <item>]... <file>...

Environment: those of epicycle.provider.
"""

import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from epicycle import body, epic, items, layout, provider
from epicycle.membership import key
from epicycle.tracking import BASE_LINE, title_branch

ISSUE_TYPE = "Feature"
# A task id of a feature file, N.<k>; its N takes the issue's number.
TASK_ID = re.compile(r"(?<![\w.])N\.(?=[0-9])")


@dataclass
class Plan:
    """One feature file."""

    path: str
    title: str
    body: str
    branch: str


def read_file(path):
    """The Plan of the file path; refuses one lacking a title line, a blank line, a Base line or a
    branch in its title."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise items.Failure(f"{path}: {error.strerror}; name a feature file") from None
    lines = text.replace("\r\n", "\n").split("\n")
    title = lines[0].strip()
    if not title or len(lines) < 3 or lines[1].strip():
        raise items.Failure(f"{path}: open the file with its title line, then a blank line, then its body")
    branch = title_branch(title)
    if branch is None:
        raise items.Failure(f"{path}: its title names no branch; open it with `<branch>`: <summary>")
    text = "\n".join(lines[2:]).strip("\n") + "\n"
    if base_index(text) is None:
        raise items.Failure(f"{path}: its body holds no Base line; add - Base: <feature or base branch>")
    return Plan(str(path), title, text, branch)


def base_index(text):
    """The index of the Base line among text's lines; None without one."""
    lines = body.lines_of(text)[0]
    return next((index for index in body.unfenced(lines) if BASE_LINE.fullmatch(lines[index])), None)


def rebased(text, posted):
    """text with its Base line naming a branch of posted (branch -> issue number) naming its issue."""
    index = base_index(text)
    lines = text.split("\n")
    match = BASE_LINE.fullmatch(lines[index])
    number = posted.get(match.group(1).strip("`"))
    if number is None:
        return text
    lines[index] = lines[index][:match.start(1)] + f"#{number}" + lines[index][match.end(1):]
    return "\n".join(lines)


def item_ref(text, repo):
    """(owner/repo, number) of an item's name; a bare number is of repo."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError as error:
        raise items.Failure(str(error)) from None
    return named or repo, number


def milestone_of(session, repo, ref):
    """The number of repo's open milestone whose description names the epic ref."""
    found = [milestone for milestone in session.milestones(repo, "open")
             if key(ref) in map(key, epic.epics_named(milestone.description))]
    if not found:
        raise items.Failure(f"no open milestone of {repo} names {ref[0]}#{ref[1]}; open one whose description "
                            f"holds the line Epic: {ref[0]}#{ref[1]}")
    return found[0].number


def named(ref):
    return f"{ref[0]}#{ref[1]}"


def checked(session, repo, number, plans, before, closes):
    """(the milestone number, the --before sub-issue or None, the --close items, the epic's
    sub-issues) of a post, read before any write; refuses a post the host or the plans rule out."""
    epic.epic_issue(session, repo, number)
    milestone = milestone_of(session, repo, (repo, number))
    subs = session.sub_issues(repo, number)
    ahead = None
    if before is not None:
        ahead = next((sub for sub in subs if sub.key == key(before)), None)
        if ahead is None:
            raise items.Failure(f"--before {named(before)} names no sub-issue of {repo}#{number}; "
                                "name one of its sub-issues")
    closing = list({item.key: item for item in (session.details(*ref) for ref in closes)}.values())
    for item in closing:
        if item.kind != "issue":
            raise items.Failure(f"--close {item.reference} is a PR; name an issue")
    for plan in plans:
        twin = next((other for other in plans if other.branch == plan.branch and other is not plan), None)
        if twin is not None:
            raise items.Failure(f"{plan.path} and {twin.path} each name {plan.branch}; drop one")
    closed = {item.key for item in closing}
    for issue in session.open_issues(repo):
        branch = title_branch(issue.title)
        held = [plan.path for plan in plans if plan.branch == branch]
        if held and issue.key not in closed and session.trusted(issue.repo, issue.author):
            raise items.Failure(f"{held[0]}: {branch} has the open feature issue {issue.reference}; "
                                "close it with --close, or drop the file")
    return milestone, ahead, closing, subs


def post(session, repo, number, plans, before, closes, repos, out=sys.stdout):
    """Posts plans as issues of repo, the epic repo#number's sub-issues, ahead of before's (a
    reference) where given; closes closes' items; refreshes the epic. A failed step stops the post,
    naming each step left undone."""
    milestone, ahead, closing, subs = checked(session, repo, number, plans, before, closes)
    epic_name = f"{repo}#{number}"
    place = f"its place among {epic_name}'s sub-issues"
    posted, branches = [], {}
    # reference -> its steps still to do, in order.
    todo = {}
    failing = ""
    try:
        for plan in plans:
            failing = f"posting {plan.path}"
            text = rebased(plan.body, branches)
            issue = session.create_issue(repo, plan.title, text, ISSUE_TYPE, milestone)
            posted.append(issue)
            branches[plan.branch] = issue.number
            filled = TASK_ID.sub(f"{issue.number}.", text)
            steps = todo[issue.reference] = [*(["its task ids"] if filled != text else []), place]
            if filled != text:
                failing = f"{issue.reference}: {steps[0]}"
                session.edit_body(repo, issue.number, lambda _: filled)
                steps.pop(0)
            failing = f"{issue.reference}: {steps[0]}"
            session.add_sub_issue(repo, number, issue, ahead)
            steps.pop(0)
            print(f"{issue.reference} posted: {plan.title}", file=out)
        names = ", ".join(f"#{issue.number}" for issue in posted)
        for item in closing:
            todo[item.reference] = ["the comment naming the posted issues", "its close as not planned",
                                    *([f"its removal from {epic_name}'s sub-issues"]
                                      if item.key in {sub.key for sub in subs} else [])]
        todo[epic_name] = ["its lists: epc epic refresh " + epic_name]
        for item in closing:
            steps = todo[item.reference]
            failing = f"{item.reference}: {steps[0]}"
            session.comment(item.repo, item.number, f"Superseded by {names}.")
            steps.pop(0)
            failing = f"{item.reference}: {steps[0]}"
            session.close_issue(item.repo, item.number, "not_planned")
            steps.pop(0)
            if steps:
                failing = f"{item.reference}: {steps[0]}"
                session.remove_sub_issue(repo, number, item)
                steps.pop(0)
            print(f"{item.reference} closed as not planned", file=out)
        failing = f"{epic_name}: {todo[epic_name][0]}"
        epic.refresh(session, repo, number, repos, out)
    except (provider.HostError, items.Failure) as error:
        parts = [f"{reference} lacks {', '.join(steps)}" for reference, steps in todo.items() if steps]
        left = [plan.path for plan in plans[len(posted):]]
        if left:
            rerun = ["epc", "plan", "post", epic_name, *(["--before", named(before)] if before else []),
                     *(arg for item in closing for arg in ("--close", item.reference)), *map(shlex.quote, left)]
            parts.append(f"files left {', '.join(left)}: {' '.join(rerun)}")
        done = ", ".join(issue.reference for issue in posted) or "none"
        raise items.Failure(f"{failing} failed: {error}; posted {done}; still to do: {'; '.join(parts)}") from None


def main(text, before, closes, files, cwd=".", out=sys.stdout):
    """epc plan post; the exit status."""
    host, repo, number = items.resolve(text, None, cwd)
    plans = [read_file(path) for path in files]
    try:
        session = provider.session_of(host)
        post(session, repo, number, plans, before and item_ref(before, repo),
             [item_ref(item, repo) for item in closes],
             epic.workspace_repos(layout.find_workspace(Path(cwd)), host), out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0
