"""epc plan post: posts a plan's feature files as issues of an epic, in the order given.

A file is its title line, a blank line, then its body. Its task ids <repo>#N.<k> name the workspace
repo it posts in; a file without one posts in the epic's repo. Each issue goes in its repo's milestone
whose description names the epic, typed Feature where the repo offers it, the epic's last sub-issue or
ahead of --before. Its body gains the line `- Epic: #<n>`, or `- Epic: <owner>/<repo>#<n>` where the
epic sits in another repo, and its task ids outside code spans and fenced blocks take its number; a
later file's Base line naming its branch in the same repo takes `#<n>`.
An open issue of the milestone holding a file's title and body is that file posted before: a rerun
completes it.
Each --close item closes as not planned, naming the plan's issues, and leaves the epic's
sub-issues. It ends with epc epic refresh of the epic.

Usage: epc plan post <epic> [--before <item>] [--close <item>]... <file>...

Environment: those of epicycle.provider.
"""

import dataclasses
import itertools
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from epicycle import body, epic, items, layout, provider
from epicycle.membership import key
from epicycle.tracking import BASE_LINE, title_branch

ISSUE_TYPE = "Feature"
# A task id of a feature file, <repo>#N.<k>; its N takes the issue's number.
TASK_ID = re.compile(r"(?<![\w.])N\.(?=[0-9])")
# The <repo> of a task id <repo>#N.<k>.
TASK_REPO = re.compile(rf"(?<![\w.-])({layout.REPO_PATTERN})#N\.(?=[0-9])")
# A feature's Epic line.
EPIC_LINE = re.compile(r"\s*(?:-\s+)?Epic:.*")
BACKTICKS = re.compile(r"`+")


@dataclass
class Plan:
    """One feature file."""

    path: str
    title: str
    body: str
    branch: str
    name: Optional[str]  # the workspace repo its task ids <repo>#N.<k> name; None for ids N.<k> alone
    repo: str = ""  # the owner/repo it posts in; placed_in sets it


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
    names = task_repos(text)
    if len(names) > 1:
        raise items.Failure(f"{path}: its task ids name the repos {', '.join(names)}; a feature is one repo: "
                            "split it into a file per repo")
    return Plan(str(path), title, text, branch, names[0] if names else None)


def task_repos(text):
    """The repos text's task ids <repo>#N.<k> outside code spans and fenced blocks name, sorted."""
    found = set()
    lines = text.split("\n")
    for index in body.unfenced(lines):
        outside_spans(lines[index], lambda part: found.update(TASK_REPO.findall(part)) or part)
    return sorted(found)


def placed_in(plans, names, repo, host):
    """plans with repo set: the owner/repo names gives their task ids' repo, else repo, the epic's.
    names: name -> owner/repo, None outside a workspace. Refuses a repo name the workspace lacks."""
    placed = []
    for plan in plans:
        if plan.name is None or (plan.name == repo.rpartition("/")[2] and plan.name not in (names or {})):
            where = repo
        elif names is None:
            raise items.Failure(f"{plan.path}: its task ids name {plan.name}; run it inside the workspace holding "
                                f"{plan.name}")
        elif plan.name in names:
            where = names[plan.name]
            if where is None:
                raise items.Failure(f"{plan.path}: its task ids name {plan.name}, whose origin is off {host.name}; "
                                    "drop the file and post it on its host by hand")
        else:
            raise items.Failure(f"{plan.path}: its task ids name {plan.name}, a repo the workspace lacks; "
                                "add it to the workspace or name one of its repos")
        placed.append(dataclasses.replace(plan, repo=where))
    return placed


def base_branch(text):
    """The branch or item text's Base line names, its backticks dropped."""
    return BASE_LINE.fullmatch(text.split("\n")[base_index(text)]).group(1).strip("`")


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


def outside_spans(line, edit):
    """line with edit applied to each part outside its code spans."""
    runs = list(BACKTICKS.finditer(line))
    out, done, at = [], 0, 0
    while at < len(runs):
        opening = runs[at]
        closing = next((run for run in runs[at + 1:] if len(run.group()) == len(opening.group())), None)
        if closing is None:
            at += 1
            continue
        out += [edit(line[done:opening.start()]), line[opening.start():closing.end()]]
        done = closing.end()
        at = runs.index(closing) + 1
    return "".join(out) + edit(line[done:])


def filled(text, number):
    """text with its task ids N.<k> outside code spans and fenced blocks numbered number.<k>."""
    lines = text.split("\n")
    for index in body.unfenced(lines):
        lines[index] = outside_spans(lines[index], lambda part: TASK_ID.sub(f"{number}.", part))
    return "\n".join(lines)


def with_epic(text, ref):
    """text with the Epic line `- Epic: <ref>` in place of its own ahead of its first heading, else
    as its first line."""
    lines = text.split("\n")
    line = f"- Epic: {ref}"
    head = list(itertools.takewhile(lambda index: not body.HEADING.match(lines[index]), body.unfenced(lines)))
    index = next((index for index in head if EPIC_LINE.fullmatch(lines[index])), None)
    if index is None:
        return "\n".join([line, *lines])
    lines[index] = line
    return "\n".join(lines)


def item_ref(text, repo):
    """(owner/repo, number) of an item's name; a bare number is of repo."""
    try:
        _, named, number = provider.parse_name(text)
    except ValueError as error:
        raise items.Failure(str(error)) from None
    return named or repo, number


def milestone_of(session, repo, ref, path):
    """repo's open milestone whose description names the epic ref; path: the file posting there."""
    found = [milestone for milestone in session.milestones(repo, "open")
             if key(ref) in map(key, epic.epics_named(milestone.description))]
    if not found:
        raise items.Failure(f"{path}: {repo} has no open milestone naming {named(ref)}; open one whose "
                            f"description holds Epic: {named(ref)}, or move the file's tasks to a repo of the epic")
    return found[0]


def named(ref):
    return f"{ref[0]}#{ref[1]}"


def short(repo, number, where):
    """The reference to repo#number from an item of the repo where: #<n> there, else qualified."""
    return f"#{number}" if repo == where else f"{repo}#{number}"


@dataclass
class Checked:
    """What a post reads before any write."""

    milestones: dict  # owner/repo -> the number of its milestone naming the epic
    ahead: object  # the --before sub-issue's Details; None without --before
    closing: list  # the --close items' Details
    placed: set  # the keys of the epic's sub-issues
    earlier: dict  # (owner/repo, branch) -> the Details of its file posted before


def checked(session, repo, number, plans, before, closes):
    """The Checked of a post; refuses a post the host or the plans rule out."""
    epic.epic_issue(session, repo, number)
    milestones = {}
    for plan in plans:
        if plan.repo not in milestones:
            milestones[plan.repo] = milestone_of(session, plan.repo, (repo, number), plan.path)
    subs = session.sub_issues(repo, number)
    placed = {sub.key for sub in subs}
    ahead = before and next((sub for sub in subs if sub.key == key(before)), None)
    closing = list({item.key: item for item in (session.details(*ref) for ref in closes)}.values())
    for item in closing:
        if item.kind != "issue":
            raise items.Failure(f"--close {item.reference} is a PR; name an issue")
    for plan in plans:
        twin = next((other for other in plans
                     if (other.repo, other.branch) == (plan.repo, plan.branch) and other is not plan), None)
        if twin is not None:
            raise items.Failure(f"{plan.path} and {twin.path} each name {plan.branch} of {plan.repo}; drop one")
    for plan in plans:
        base = base_branch(plan.body)
        homes = {other.repo for other in plans if other.branch == base}
        if homes and plan.repo not in homes:
            raise items.Failure(f"{plan.path}: its Base {base} is a feature of {sorted(homes)[0]}; name a feature "
                                f"of {plan.repo} or its base branch; a feature of {plan.repo} named {base} goes by its "
                                "issue, #<n>")
    closed = {item.key for item in closing}
    held = {}
    for plan_repo in milestones:
        for issue in session.open_issues(plan_repo):
            if issue.key not in closed and session.trusted(issue.repo, issue.author):
                held.setdefault((plan_repo, title_branch(issue.title)), []).append(issue)
    earlier, branches = {}, {}
    for plan in plans:
        for issue in held.get((plan.repo, plan.branch), ()):
            if posted_before(issue, plan, milestones[plan.repo], short(repo, number, plan.repo), branches):
                earlier[(plan.repo, plan.branch)] = issue
                branches[(plan.repo, plan.branch)] = issue.number
            else:
                raise items.Failure(f"{plan.path}: {plan.branch} has the open feature issue {issue.reference}; "
                                    "close it with --close, or drop the file")
    # A --before item outside the sub-issues passes once each plan's issue is among them.
    if before is not None and ahead is None and not all(
            (plan.repo, plan.branch) in earlier and earlier[(plan.repo, plan.branch)].key in placed
            for plan in plans):
        raise items.Failure(f"--before {named(before)} names no sub-issue of {repo}#{number}; "
                            "name one of its sub-issues")
    return Checked({name: milestone.number for name, milestone in milestones.items()}, ahead, closing, placed,
                   earlier)


def same_repo(branches, repo):
    """branch -> issue number of branches ((owner/repo, branch) -> issue number) in repo."""
    return {branch: number for (held, branch), number in branches.items() if held == repo}


def posted_before(issue, plan, milestone, epic_ref, branches):
    """Whether issue is plan posted before in milestone, its Epic line naming epic_ref: its title, and
    its body as posted with branches ((owner/repo, branch) -> issue number) posted ahead of it."""
    if issue.title != plan.title or issue.milestone != milestone.title:
        return False
    expected = with_epic(rebased(plan.body, same_repo(branches, plan.repo)), epic_ref)
    return filled(issue.body.replace("\r\n", "\n"), issue.number).rstrip() == filled(expected, issue.number).rstrip()


def commented(session, item, text):
    """Whether item, an issue's Details, holds the comment text by an author with write access."""
    return any(part.body == text and session.trusted(item.repo, part.author) for part in session.parts(item))


def post(session, repo, number, plans, before, closes, repos, out=sys.stdout):
    """Posts plans, each in its repo, as the epic repo#number's sub-issues, ahead of before's (a
    reference) where given, completing a plan's issue posted before; closes closes' items;
    refreshes the epic. A failed step stops the post, naming each step left undone and the rerun
    completing it."""
    found = checked(session, repo, number, plans, before, closes)
    epic_name = f"{repo}#{number}"
    place = f"its place among {epic_name}'s sub-issues"
    placed = found.placed
    posted, branches = [], {}
    # reference -> its steps still to do, in order.
    todo = {}
    failing = ""
    try:
        for plan in plans:
            issue = found.earlier.get((plan.repo, plan.branch))
            if issue is None:
                failing = f"posting {plan.path}"
                text = with_epic(rebased(plan.body, same_repo(branches, plan.repo)), short(repo, number, plan.repo))
                issue = session.create_issue(plan.repo, plan.title, text, ISSUE_TYPE, found.milestones[plan.repo])
            posted.append(issue)
            branches[(plan.repo, plan.branch)] = issue.number
            steps = todo[issue.reference] = ["its task ids", *([place] if issue.key not in placed else [])]
            failing = f"{issue.reference}: {steps[0]}"
            session.edit_body(plan.repo, issue.number, lambda held: filled(held, issue.number))
            steps.pop(0)
            if steps:
                failing = f"{issue.reference}: {steps[0]}"
                session.add_sub_issue(repo, number, issue, found.ahead)
                steps.pop(0)
            print(f"{issue.reference} posted: {plan.title}", file=out)
        for item in found.closing:
            todo[item.reference] = [*(["the comment naming the posted issues", "its close as not planned"]
                                      if item.state != "closed" else []),
                                    *([f"its removal from {epic_name}'s sub-issues"] if item.key in placed else [])]
        todo[epic_name] = ["its lists: epc epic refresh " + epic_name]
        for item in found.closing:
            steps = todo[item.reference]
            if item.state != "closed":
                failing = f"{item.reference}: {steps[0]}"
                text = f"Superseded by {', '.join(short(issue.repo, issue.number, item.repo) for issue in posted)}."
                if not commented(session, item, text):
                    session.comment(item.repo, item.number, text)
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
            parts.append(f"files left {', '.join(left)}")
        rerun = ["epc", "plan", "post", epic_name, *(["--before", named(before)] if before else []),
                 *(arg for item in found.closing for arg in ("--close", item.reference)),
                 *(shlex.quote(plan.path) for plan in plans)]
        done = ", ".join(issue.reference for issue in posted) or "none"
        raise items.Failure(f"{failing} failed: {error}; posted {done}; still to do: {'; '.join(parts)}; "
                            f"rerun {' '.join(rerun)}") from None


def main(text, before, closes, files, cwd=".", out=sys.stdout):
    """epc plan post; the exit status."""
    host, repo, number = items.resolve(text, None, cwd)
    plans = [read_file(path) for path in files]
    names = epic.workspace_names(layout.find_workspace(Path(cwd)), host)
    plans = placed_in(plans, names, repo, host)
    try:
        session = provider.session_of(host)
        post(session, repo, number, plans, before and item_ref(before, repo),
             [item_ref(item, repo) for item in closes], [served for served in (names or {}).values() if served], out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0
