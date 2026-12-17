"""epc plan add: posts feature files as feature issues of an epic or of the backlog, in the order
given, or opens the feature issue of a patch's open PR; epc plan move and cancel re-place and end a
feature.

A file is its title line, a blank line, then its body; its title names its branch, `<type>/<slug>`
with a commit type. Its task ids <repo>#N.<k> name the workspace repo it posts in; a file without one
posts in the epic's repo. In an epic, each issue goes in its repo's milestone whose description names
the epic, typed Feature where the repo offers it, the epic's last sub-issue or ahead of --before; its
body gains the line `- Epic: #<n>`, or `- Epic: <owner>/<repo>#<n>` where the epic sits in another
repo. In the backlog, --backlog, an issue has no milestone, Epic line or sub-issue, its status
Backlog, and each file's task ids name its repo. The issue's number fills its task ids outside code
spans and fenced blocks; a later file's Base line naming its branch in the same repo takes `#<n>`.
An open issue holding a file's title and body, in the epic's milestone or, in the backlog, in none,
is that file posted before: a rerun completes it. A post into an epic ends with epc epic refresh.

--pr <pr> posts one feature for a patch's open PR of a branch of its repo, opened by a core
author: titled "`<branch>`: <summary>", the summary the PR title without its type; its Base the
PR's base; `## Tasks` holding `- [x] <repo>#<n>.1 <summary>: <commit>`, the commit landing the
patch's task <repo>#0.1; then the PR body's Decisions. With the agents' app, where the workspace holds
the branch, its Owner line names the agents' bot. The PR gains `- Closes #<n>`, its Epic line
names the issue's epic, none in the backlog, and it drops its Decisions. A rerun where the branch's
open feature issue holds that checked line, in the place given, finishes the move: each PR Decision
whose name the issue lacks joins the issue first; a name both hold with other text, and an unnamed
Decision the issue lacks, are refused. The copied Decisions keep their task ids as written.

move sets an open feature issue's place. Into an epic, its own included: the epic's last sub-issue or
ahead of --before, its repo's milestone of the epic, the Epic line, status Todo, Backlog while the
epic is in Backlog; within its own epic a status of In progress or In review stays. To the backlog:
no sub-issue, milestone or Epic line, status Backlog. Base becomes the default branch outside its own
epic (its Epic line's, else its milestone's). It writes the body, then the sub-issue, milestone and
status, then the lists of each epic it leaves or joins; a rerun finishes.
cancel makes the backlog's edits, comments the reason, removes the feature's local worktrees and
branch with their work, then closes the issue as not planned. A cancel, or a move to the backlog or
another epic, refuses while a feature outside that epic has a Base line naming this one, naming that
feature's move, its Base then the default branch. move keeps each feature after the one its Base line
names among the epic's sub-issues, and refuses a local worktree or a core author's open PR where the
Base or the epic changes; cancel refuses a core author's open PR and a feature whose PR merged.

Usage: epc plan add (<epic> [--before <item>] | --backlog) (<file>... | --pr <pr>)
       epc plan move <item> (--epic <epic> [--before <item>] | --backlog)
       epc plan cancel <item> --reason <text>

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

from epicycle import body, commit_message, config, epic, items, layout, membership, provider, tracking, worktree
from epicycle.branches import has_ref, task_branch
from epicycle.membership import key
from epicycle.tracking import BASE_LINE, title_branch
from epicycle.workspace import git

USAGE = "epc plan add (<epic> [--before <item>] | --backlog) (<file>... | --pr <pr>)"
MOVE_USAGE = "epc plan move <item> (--epic <epic> [--before <item>] | --backlog)"
ISSUE_TYPE = "Feature"
BACKLOG = "Backlog"
TODO = "Todo"
# The statuses a move within the feature's own epic keeps.
KEPT = ("In progress", "In review")
# A task id of a feature file, <repo>#N.<k>; its N takes the issue's number.
TASK_ID = re.compile(r"(?<![\w.])N\.(?=[0-9])")
# The <repo> of a task id <repo>#N.<k>.
TASK_REPO = re.compile(rf"(?<![\w.-])({layout.REPO_PATTERN})#N\.(?=[0-9])")
# A feature's Epic line.
EPIC_LINE = re.compile(r"\s*(?:-\s+)?Epic:.*")
BACKTICKS = re.compile(r"`+")


@dataclass
class Plan:
    """One feature file, or the feature of a patch's PR."""

    path: str  # the file, or the PR's reference
    title: str
    body: str
    branch: str
    name: Optional[str]  # the workspace repo its task ids <repo>#N.<k> name; None for ids N.<k> alone
    repo: str = ""  # the owner/repo it posts in; placed_in sets it
    kept: Optional[str] = None  # the section its task-id fill leaves as it is


def check_branch(branch, where, fix="name it <type>/<slug>"):
    """Refuses branch, of where, outside `<type>/<slug>`, the type a commit type, naming fix."""
    kind, _, slug = branch.partition("/")
    if kind not in commit_message.TYPES or not slug or any(char.isspace() for char in branch):
        raise items.Failure(f"{where}: its branch {branch} is outside <type>/<slug>; {fix}, the type one of "
                            f"{', '.join(commit_message.TYPES)}")


def read_file(path):
    """The Plan of the file path; refuses one lacking a title line, a blank line, a Base line or a
    branch in its title, and a branch outside `<type>/<slug>`."""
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
    check_branch(branch, path)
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
    """plans, each placed in the owner/repo names gives its task ids' repo, else in repo, the epic's,
    None for the backlog; refuses a repo the workspace lacks or another host serves, named repos
    outside a workspace, and in the backlog a file whose task ids name no repo."""
    placed = []
    for plan in plans:
        own = repo is not None and plan.name == repo.rpartition("/")[2] and plan.name not in (names or {})
        if plan.name is None and repo is None:
            raise items.Failure(f"{plan.path}: its task ids name no repo; a backlog feature names its repo in them: "
                                "write <repo>#N.<k>")
        if plan.name is None or own:
            where = repo
        elif names is None:
            raise items.Failure(f"{plan.path}: its task ids name {plan.name}; run `epc plan add` inside the workspace holding "
                                f"{plan.name}")
        elif plan.name in names:
            where = names[plan.name]
            if where is None:
                raise items.Failure(f"{plan.path}: its task ids name {plan.name}, whose origin is off {host.name}; "
                                    f"move the file's tasks to a {host.name} repo of the epic")
        else:
            raise items.Failure(f"{plan.path}: its task ids name {plan.name}, a repo the workspace lacks; "
                                "run `epc repo add <url>`, or name a repo of the workspace")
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


def filled(text, number, kept=None):
    """text with its task ids N.<k> outside code spans, fenced blocks and the section kept numbered
    number.<k>."""
    lines = text.split("\n")
    span = body.section(lines, kept) if kept else None
    for index in body.unfenced(lines):
        if span is None or not span[0] <= index < span[1]:
            lines[index] = outside_spans(lines[index], lambda part: TASK_ID.sub(f"{number}.", part))
    return "\n".join(lines)


def with_epic(text, ref):
    """text with the Epic line `- Epic: <ref>` in place of its own ahead of its first heading, else
    as its first line; for ref None, without its own."""
    lines = text.split("\n")
    head = list(itertools.takewhile(lambda index: not body.HEADING.match(lines[index]), body.unfenced(lines)))
    index = next((index for index in head if EPIC_LINE.fullmatch(lines[index])), None)
    if ref is None:
        return text if index is None else "\n".join(lines[:index] + lines[index + 1:])
    line = f"- Epic: {ref}"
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


def milestone_of(session, repo, ref, path, other=", or move the file's tasks to a repo of the epic"):
    """repo's open milestone whose description names the epic ref; path: the item posting there;
    other: the refusal's fix past opening the milestone."""
    found = [milestone for milestone in session.milestones(repo, "open")
             if key(ref) in map(key, epic.epics_named(milestone.description))]
    if not found:
        raise items.Failure(f"{path}: {repo} has no open milestone naming {named(ref)}; open one whose "
                            f"description holds Epic: {named(ref)}{other}")
    return found[0]


def named(ref):
    return f"{ref[0]}#{ref[1]}"


def short(repo, number, where):
    """The reference to repo#number from an item of the repo where: #<n> there, else qualified."""
    return f"#{number}" if repo == where else f"{repo}#{number}"


def fix_ref(names, ref):
    """ref, an (owner/repo, number), as a printed command names it: its bare number in a workspace of
    one repo whose origin is ref's repo, else <owner>/<repo>#<n>."""
    served = list((names or {}).values())
    if len(served) == 1 and served[0] and served[0].lower() == ref[0].lower():
        return str(ref[1])
    return named(ref)


@dataclass
class Checked:
    """What a post reads before any write."""

    milestones: dict  # owner/repo -> its Milestone naming the epic; None in the backlog
    ahead: object  # the --before sub-issue's Details; None without --before
    placed: set  # the keys of the epic's sub-issues
    earlier: dict  # (owner/repo, branch) -> the Details of its file posted before


def checked(session, place, plans, before, made=None):
    """The Checked of a post into the epic place, an (owner/repo, number), or the backlog for None;
    refuses a post the host or the plans rule out. made: the open feature issue a rerun of --pr
    finishes."""
    milestones, subs = {}, []
    if place is not None:
        epic.epic_issue(session, *place)
        for plan in plans:
            if plan.repo not in milestones:
                milestones[plan.repo] = milestone_of(session, plan.repo, place, plan.path)
        subs = session.sub_issues(*place)
    else:
        milestones = dict.fromkeys(plan.repo for plan in plans)
    placed = {sub.key for sub in subs}
    ahead = before and next((sub for sub in subs if sub.key == key(before)), None)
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
                                f"of {plan.repo} by its issue, #<n>, or {plan.repo}'s base branch")
    held = {}
    for plan_repo in milestones:
        for issue in session.open_issues(plan_repo):
            if session.trusted(issue.repo, issue.author):
                held.setdefault((plan_repo, title_branch(issue.title)), []).append(issue)
    earlier, branches = {}, {}
    for plan in plans:
        epic_ref = place and short(*place, plan.repo)
        for issue in held.get((plan.repo, plan.branch), ()):
            if (made is not None and issue.key == made.key) or posted_before(
                    issue, plan, milestones[plan.repo], epic_ref, branches):
                earlier[(plan.repo, plan.branch)] = issue
                branches[(plan.repo, plan.branch)] = issue.number
            else:
                raise items.Failure(f"{plan.path}: {plan.branch} has the open feature issue {issue.reference}; "
                                    "drop the file, or name another branch in its title")
    # A --before item outside the sub-issues passes once each plan's issue is among them.
    if before is not None and ahead is None and not all(
            (plan.repo, plan.branch) in earlier and earlier[(plan.repo, plan.branch)].key in placed
            for plan in plans):
        raise items.Failure(f"--before {named(before)} names no sub-issue of {named(place)}; "
                            "name one of its sub-issues")
    return Checked(milestones, ahead, placed, earlier)


def same_repo(branches, repo):
    """branch -> issue number of branches ((owner/repo, branch) -> issue number) in repo."""
    return {branch: number for (held, branch), number in branches.items() if held == repo}


def posted_before(issue, plan, milestone, epic_ref, branches):
    """Whether issue is plan posted before in milestone, None for none, its Epic line naming epic_ref,
    None for none: its title, and its body as posted with branches ((owner/repo, branch) -> issue
    number) posted ahead of it."""
    if issue.title != plan.title or issue.milestone != (milestone.title if milestone else ""):
        return False
    expected = with_epic(rebased(plan.body, same_repo(branches, plan.repo)), epic_ref)
    return (filled(issue.body.replace("\r\n", "\n"), issue.number, plan.kept).rstrip()
            == filled(expected, issue.number, plan.kept).rstrip())


def put_status(session, issue, status, rerun, out):
    """Sets issue's status to status where it holds another; a failure prints the line naming it and
    rerun."""
    try:
        session.set_status(issue, status)
    except provider.HostError as error:
        print(f"{issue.reference}: its status {status} went unwritten: {error}; run `{shlex.join(rerun)}` again", file=out)


def post(session, place, plans, before, repos, rerun, out=sys.stdout, made=None):
    """Posts plans, each in its repo, as the epic place's sub-issues, ahead of before's (a reference)
    where given, then refreshes the epic; for place None, in the backlog. Completes a plan's issue
    posted before, made included. A failed step stops the post, naming each step left undone and
    rerun, the command completing it; tracking.Owned stops it as it is. Returns the issues posted."""
    found = checked(session, place, plans, before, made)
    epic_name = place and named(place)
    where = f"its place among {epic_name}'s sub-issues"
    posted, branches = [], {}
    # reference -> its steps still to do, in order.
    todo = {}
    failing = ""
    try:
        for plan in plans:
            issue = found.earlier.get((plan.repo, plan.branch))
            if issue is None:
                failing = f"posting {plan.path}"
                text = with_epic(rebased(plan.body, same_repo(branches, plan.repo)),
                                 place and short(*place, plan.repo))
                milestone = found.milestones[plan.repo]
                issue = session.create_issue(plan.repo, plan.title, text, ISSUE_TYPE, milestone and milestone.number)
            posted.append(issue)
            branches[(plan.repo, plan.branch)] = issue.number
            steps = todo[issue.reference] = ["its task ids",
                                             *([where] if place and issue.key not in found.placed else [])]
            failing = f"{issue.reference}: {steps[0]}"
            session.edit_body(plan.repo, issue.number, lambda held: filled(held, issue.number, plan.kept))
            steps.pop(0)
            if steps:
                failing = f"{issue.reference}: {steps[0]}"
                session.add_sub_issue(*place, issue, found.ahead)
                steps.pop(0)
            if place is None:
                put_status(session, issue, BACKLOG, rerun, out)
            print(f"{issue.reference} posted: {plan.title}", file=out)
        if place is not None:
            todo[epic_name] = ["its lists: run `epc epic refresh " + epic_name + "`"]
            failing = f"{epic_name}: its lists"
            epic.refresh(session, *place, repos, out)
    except tracking.Owned:
        raise
    except (provider.HostError, items.Failure) as error:
        parts = [f"{reference} lacks {', '.join(steps)}" for reference, steps in todo.items() if steps]
        left = [plan.path for plan in plans[len(posted):]]
        if left:
            parts.append(f"files left {', '.join(left)}")
        done = ", ".join(issue.reference for issue in posted) or "none"
        raise items.Failure(f"{failing} failed: {error}; posted {done}; still to do: {'; '.join(parts)}; "
                            f"run `{shlex.join(rerun)}` again") from None
    return posted


@dataclass
class Patch:
    """A patch's open PR, read for --pr."""

    pull: object  # the PR's Details
    name: str  # its repo's name in the workspace
    commit: str  # the commit landing the patch's task, twelve hex digits
    made: object  # the branch's open feature issue a run made from the PR; None before
    decisions: tuple  # the PR's Decisions, as body.held_decisions reads them
    owner: Optional[str] = None  # the login of the Owner line of the issue it opens (patch_owner); None


def landed(ws, name, pull, rerun):
    """The newest commit, twelve hex digits, landing the patch's task of the repo name on pull's head
    past its base; origin fetched where the checkout lacks the head. Refuses a patch whose task never
    landed. rerun: the command running again once origin holds the head."""
    primary, task = layout.path(ws, name), tracking.patch_task(name)
    if not has_ref(primary, f"{pull.sha}^{{commit}}"):
        git("fetch", "-q", "origin", cwd=primary)
    if not has_ref(primary, f"{pull.sha}^{{commit}}"):
        raise items.Failure(f"{pull.reference}: its head {pull.sha[:12]} is missing from origin of {name}; "
                            f"run `{shlex.join(rerun)}` again once origin holds that commit")
    base = tracking.base_ref(primary, name, pull.base)
    found = [commit for held, commit, _ in tracking.landings(primary, base, pull.head, pull.sha) if held == task]
    if not found:
        raise items.Failure(f"{pull.reference} holds no commit of {task} past {pull.base}; run "
                            f"`{tracking.finish_command(task, pull.head, tracking.MESSAGE, None)}`")
    return found[-1][:12]


def made_from(issue, name, commit):
    """Whether issue holds the task line <name>#<n>.1, or #N.1, checked at commit."""
    entries = tracking.task_entries(body.lines_of(issue.body)[0])
    return any(entries[task][2:] == (tracking.DONE, commit)
               for task in (f"{name}#{issue.number}.1", f"{name}#N.1") if task in entries)


def patch_of(session, ws, names, ref, rerun):
    """The Patch of the PR ref, an (owner/repo, number). Refuses an issue, a PR by an author
    outside the core trust level, a fork's, a closed one, a branch outside <type>/<slug>, a repo the
    workspace lacks, an open task folder of the patch's task, a branch with another feature issue, a
    PR naming another feature issue and a patch whose task never landed. rerun: the command
    running --pr again."""
    pull = session.details(*ref)
    if pull.kind != "pr":
        raise items.Failure(f"{pull.reference} is an issue; --pr takes a patch's open PR")
    if not session.trusted(pull.repo, pull.author):
        raise items.Failure(f"{pull.reference} {'pr (fork)' if pull.fork else 'pr'} {pull.state} {pull.author}: "
                            "opened by an author outside the core trust level; epc takes no branch from that PR")
    if pull.fork:
        raise items.Failure(f"{pull.reference} is a fork's PR; --pr takes a PR of a branch of {pull.repo}")
    if pull.state not in ("open", "draft"):
        raise items.Failure(f"{pull.reference} is {pull.state}; --pr takes a patch's open PR")
    check_branch(pull.head, pull.reference, "open the patch's PR from a <type>/<slug> branch")
    name = next((held for held, own in names.items() if own and own.lower() == pull.repo.lower()), None)
    if name is None:
        raise items.Failure(f"the workspace holds no repo whose origin is {pull.repo}; run `epc repo add <url>`")
    worktree.chosen_repos(ws, [name], ws.root)
    task = tracking.patch_task(name)
    if pull.head in worktree.task_features(ws, name, task):
        raise items.Failure(f"a task folder holds {task} of {pull.head}; run "
                            f"`{tracking.finish_command(task, pull.head, tracking.MESSAGE, None)}` first")
    try:
        decisions = body.held_decisions(pull.body)
    except ValueError as error:
        raise items.Failure(f"{pull.reference}: {error}") from None
    commit = landed(ws, name, pull, rerun)
    issue = tracking.Issues(session, [pull.repo]).feature(pull.head, pull.repo)
    made = issue if issue is not None and made_from(issue, name, commit) else None
    if issue is not None and made is None:
        raise items.Failure(f"{pull.head} has the feature issue {issue.reference}; add the line - Closes #{issue.number} "
                            f"to {pull.reference}'s body: run `gh pr edit {pull.number} -R {pull.repo} --body-file <file>`")
    held = membership.feature_named(pull)
    if held is not None and (made is None or key(held) != made.key):
        ref = short(*held, pull.repo)
        raise items.Failure(f"{pull.reference} names the feature issue {ref} in its Closes line; drop its Closes line, "
                            f"or reopen {ref}")
    return Patch(pull, name, commit, made, decisions)


def patch_owner(session, ws, patch, out):
    """The agents' bot, the Owner of the feature issue patch's PR opens, with the agents' app where the
    workspace holds the PR's branch; None. An unread bot warns."""
    pull = patch.pull
    if not session.app() or not has_ref(layout.path(ws, patch.name), f"refs/heads/{pull.head}"):
        return None
    try:
        return session.tokens.bot()
    except provider.HostError as error:
        add = ["epc", "worktree", "add", pull.head, *(["--repo", patch.name] if len(ws.repos) > 1 else [])]
        print(f"{pull.reference}: the agents' bot went unread: {error}; its feature issue opens without an Owner "
              f"line; run `{shlex.join(add)}` to write the line", file=out, flush=True)
        return None


def without_decisions(text):
    """text without its Decisions section."""
    lines, newline = body.lines_of(text)
    span = body.section(lines, body.DECISIONS)
    if span is None:
        return text
    head, tail = body.trimmed(lines[:span[0]]), body.trimmed(lines[span[1]:])
    out = head + ([""] if head and tail else []) + tail
    return newline.join(out) + (newline if text.endswith(newline) else "")


def patch_plan(patch):
    """The Plan of the feature of patch's PR, its body holding the PR's Decisions."""
    pull = patch.pull
    title = pull.title[len(provider.DRAFT_PREFIX):] if pull.title.startswith(provider.DRAFT_PREFIX) else pull.title
    summary = tracking.summary(title)
    lines = body.lines_of(pull.body)[0]
    span = body.section(lines, body.DECISIONS)
    held = body.trimmed(lines[span[0] + 1:span[1]]) if span else []
    text = "\n".join([f"- Base: `{pull.base}`", "", f"## {tracking.TASKS}", "",
                      f"- [x] {patch.name}#N.1 {summary}: {patch.commit}",
                      *(["", f"## {body.DECISIONS}", "", *held] if held else []), ""])
    if patch.owner is not None:
        text = tracking.with_owner(text, patch.owner)
    return Plan(pull.reference, f"`{pull.head}`: {summary}", text, pull.head, patch.name, pull.repo, body.DECISIONS)


def epic_held(issue):
    """The epic, (owner/repo, number), issue's Epic line ahead of its first heading names; None."""
    lines = body.lines_of(issue.body)[0]
    for index in itertools.takewhile(lambda index: not body.HEADING.match(lines[index]), body.unfenced(lines)):
        match = epic.PULL_EPIC_LINE.fullmatch(lines[index])
        if match:
            return membership.reference(match.group(1), issue.repo)
    return None


def made_place(session, patch, place, names, pull_fix, rerun):
    """Refuses a rerun into place, the epic or None for the backlog, of patch's feature issue posted
    elsewhere: its Epic line or milestone other than place's, naming the rerun of its own place; and
    an issue whose Epic line and milestone disagree, naming rerun."""
    issue = patch.made
    held = epic_held(issue)
    holds = f"{'Epic: ' + named(held) if held else 'no Epic line'} and the milestone {issue.milestone or 'none'}"
    if issue.milestone:
        found = next((item for item in session.milestones(issue.repo) if item.title == issue.milestone), None)
        epics = [key(ref) for ref in epic.epics_named(found.description)] if found else []
        agree = held is not None and key(held) in epics
    else:
        agree = held is None
    if not agree:
        raise items.Failure(f"{issue.reference} holds {holds}, which disagree; restore its Epic line, or clear its "
                            f"milestone, then run `{shlex.join(rerun)}` again")
    milestone = milestone_of(session, issue.repo, place, patch.pull.reference).title if place else ""
    if (held and key(held)) == (place and key(place)) and issue.milestone == milestone:
        return
    where = fix_ref(names, held) if held else "--backlog"
    raise items.Failure(f"{issue.reference}, the feature issue made from {patch.pull.reference}, holds {holds}; "
                        f"run `epc plan add {where} --pr {pull_fix}`")


def pull_lines(text, number, epic_lines):
    """The PR body text opening with `- Closes #<number>`, then epic_lines in place of its Epic line,
    without its Decisions section."""
    text = tracking.with_line(text, membership.CLOSES_LINE, f"- Closes #{number}", first=True)
    lines, newline = body.lines_of(text)
    top = len(list(itertools.takewhile(lambda line: tracking.TOP_ITEM.match(line), lines)))
    kept = [line for line in lines[:top] if not epic.PULL_EPIC_LINE.fullmatch(line)]
    return without_decisions(newline.join(kept[:1] + epic_lines + kept[1:] + lines[top:]))


def moved(session, patch, issue, place, rerun, item, out):
    """Puts each PR Decision whose name issue lacks on issue, refusing a name both hold with other
    text; then gives the PR the line `- Closes #<n>` naming issue and the Epic line of place, None
    for none, dropping its Decisions. item: issue as a fix names it."""
    pull = patch.pull
    given, loose = patch.decisions

    def merged(text):
        try:
            held, held_loose = body.held_decisions(text)
        except ValueError as error:
            raise items.Failure(str(error)) from None
        for line in loose:
            if line not in held_loose:
                raise items.Failure(f"{pull.reference} holds the unnamed Decision {line.splitlines()[0]!r}, which "
                                    f"{issue.reference} lacks; run `epc issue decide {item} "
                                    f"<name> --file <file>`, drop it from the PR, then run `{shlex.join(rerun)}` again")
        for name, decision in given.items():
            if name not in held:
                try:
                    text = body.put_decision(text, name, decision)
                except ValueError as error:
                    raise items.Failure(f"{issue.reference}: {error}; run "
                                        f"`epc issue decide {item} {shlex.quote(name)} --file <file> --topic <topic>`, "
                                        f"then `{shlex.join(rerun)}`") from None
            elif body.decision_lines(name, held[name]) != body.decision_lines(name, decision):
                raise items.Failure(f"{pull.reference} and {issue.reference} each hold the Decision {name}, with other "
                                    f"text; to keep the PR's, run `epc issue decide {item} {shlex.quote(name)} "
                                    f"--file <file>`, then `{shlex.join(rerun)}`")
        return text

    step = f"{issue.reference}: the Decisions of {pull.reference}"
    try:
        if given or loose:
            session.edit_body(issue.repo, issue.number, merged)
        step = f"{pull.reference}: its Closes line"
        epic_lines = tracking.epic_line(session, pull.repo, place)
        wrote = session.edit_body(pull.repo, pull.number, lambda text: pull_lines(text, issue.number, epic_lines))
    except provider.HostError as error:
        raise items.Failure(f"{step} failed: {error}; posted {issue.reference}; run `{shlex.join(rerun)}` again") from None
    print(f"{pull.reference} Closes #{issue.number}" + ("" if wrote else ", already"), file=out)


def check_patches(session, ws, names, plans, head):
    """Refuses a plan whose branch holds its repo's patch task: open in a task folder, naming its
    landing, then head's post of the patch's PR; or landed without a feature issue, naming the post
    tracking.patch_fix gives, as head."""
    issues = tracking.Issues(session, sorted({plan.repo for plan in plans}))
    for plan in plans:
        name = held_repo(names, plan.repo)
        if name is None:
            continue
        task = tracking.patch_task(name)
        if (layout.path(ws, name, plan.branch, task) / ".git").exists():
            raise items.Failure(f"{plan.path}: {plan.branch} holds the open patch task {task}; run "
                                f"`{tracking.finish_command(task, plan.branch, tracking.MESSAGE)}`, then "
                                f"`{shlex.join(head)} --pr <pr>`")
        if issues.feature(plan.branch, plan.repo) is None and tracking.patch_landed(issues, ws, name, plan.branch):
            fix = tracking.patch_fix(ws, name, plan.branch, landed=True, held=False)
            raise items.Failure(f"{plan.path}: {plan.branch} holds the landed patch task {task}; "
                                + fix.replace("epc plan add <epic>", shlex.join(head)))


def main(text, before, files, backlog=False, pull=None, cwd=".", out=sys.stdout):
    """epc plan add; text: the epic, or with backlog the first file. The exit status."""
    if backlog and text is not None:
        if worktree.item_of(text) is not None:
            raise items.Failure(f"--backlog posts outside an epic; drop the epic {text}: {USAGE}")
        text, files = None, [text, *files]
    if not backlog and (text is None or worktree.item_of(text) is None):
        raise items.Failure(f"name the epic, or pass --backlog: {USAGE}")
    if backlog and before is not None:
        raise items.Failure("--before places features among an epic's sub-issues; drop --before, or name the epic in "
                            "place of --backlog")
    if pull is not None and files:
        raise items.Failure(f"--pr takes no file; post the files in a run of their own: {USAGE}")
    if pull is None and not files:
        raise items.Failure(f"name the feature files, or --pr <pr>: {USAGE}")
    place = None
    host = provider.PROVIDERS[0]
    if text is not None:
        host, repo, number = items.resolve(text, None, cwd)
        place = (repo, number)
    before = before and item_ref(before, place[0])
    root = layout.find_workspace(Path(cwd))
    names = epic.workspace_names(root, host)
    head = ["epc", "plan", "add", *([fix_ref(names, place)] if place else ["--backlog"]),
            *(["--before", fix_ref(names, before)] if before else [])]
    try:
        if pull is None:
            plans = placed_in([read_file(path) for path in files], names, place and place[0], host)
            session = provider.session_of(host)
            if root is not None:
                check_patches(session, config.load_workspace(root), names, plans, head)
            post(session, place, plans, before, epic.served_repos(names), [*head, *files], out)
            return 0
        _, pull_repo, pull_number = items.resolve(pull, None, cwd)
        if root is None:
            raise items.Failure("--pr takes a PR of a workspace's repo; run `epc plan add` inside the workspace")
        session = provider.session_of(host)
        ws = config.load_workspace(root)
        pull_fix = fix_ref(names, (pull_repo, pull_number))
        rerun = [*head, "--pr", pull_fix]
        patch = patch_of(session, ws, names, (pull_repo, pull_number), rerun)
        if patch.made is not None:
            made_place(session, patch, place, names, pull_fix, rerun)
        else:
            patch.owner = patch_owner(session, ws, patch, out)
        issue = post(session, place, [patch_plan(patch)], before, epic.served_repos(names), rerun, out,
                     patch.made)[0]
        moved(session, patch, issue, place, rerun, fix_ref(names, (issue.repo, issue.number)), out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    return 0


@dataclass
class Moving:
    """What a move reads before any write."""

    left: list  # (owner/repo, number) of each epic it leaves: those its Epic line and its milestone name
    holders: list  # those of left whose sub-issues hold it
    milestone: object  # the Milestone it joins; None in the backlog
    subs: list  # the Details of the epic's sub-issues; none in the backlog
    ahead: object  # the --before sub-issue's Details; None for last
    base: Optional[str]  # the branch its Base line takes; None keeps it
    status: str


def feature_of(session, ref, names):
    """(the Details, the branch its title names) of ref's issue, a core author's feature issue; refuses a
    PR and a title naming no branch."""
    issue = session.details(*ref)
    if not session.trusted(issue.repo, issue.author):
        raise items.Failure(f"{issue.reference} {issue.kind} {issue.state} {issue.author}: opened by an author outside "
                            "the core trust level; name a feature issue you or a writer opened")
    if issue.kind != "issue":
        held = membership.feature_named(issue)
        raise items.Failure(f"{issue.reference} is a PR; name its feature issue"
                            + (f": {fix_ref(names, held)}" if held else ""))
    branch = title_branch(issue.title)
    if branch is None:
        raise items.Failure(f"the title of {issue.reference} names no branch; title it \"`<type>/<slug>`: <summary>\"")
    return issue, branch


def base_key(session, issue):
    """The key of the feature issue issue's Base line names; None for a base branch or no line."""
    index = base_index(issue.body)
    if index is None:
        return None
    text = BASE_LINE.fullmatch(body.lines_of(issue.body)[0][index]).group(1)
    ref = membership.reference(text, issue.repo)
    if ref is not None:
        return key(ref)
    found = tracking.Issues(session, [issue.repo]).feature(text.strip("`"), issue.repo)
    return found and found.key


def check_open_pull(session, issue, branch):
    """Refuses issue's feature while its branch has a core author's open PR, naming its close."""
    pull = next((pull for pull in session.head_pulls(issue.repo, branch, "open") if session.trusted_open(pull)), None)
    if pull is not None:
        raise items.Failure(f"{pull.reference}, the PR of {branch}, is open; run "
                            f"`gh pr close {pull.number} -R {pull.repo}` first")


def dependents_of(session, issue, branch):
    """The open features whose Base line names issue, by its issue or its branch, in the sub-issue
    order of its own epic, the rest after."""
    found = []
    for other in tracking.Issues(session, [issue.repo]).features():
        index = base_index(other.body)
        if other.key == issue.key or index is None:
            continue
        text = BASE_LINE.fullmatch(body.lines_of(other.body)[0][index]).group(1)
        ref = membership.reference(text, other.repo)
        if (key(ref) == issue.key) if ref else text.strip("`") == branch:
            found.append(other)
    if found:
        held = epics_held(session, issue)
        order = [sub.key for sub in session.sub_issues(*held[0])] if held else []
        found.sort(key=lambda other: order.index(other.key) if other.key in order else len(order))
    return found


def check_dependents(session, issue, dependents, names, place, cancelling=False):
    """Refuses issue's move to place, an epic or None for the backlog, or on cancel its cancel, while
    dependents' Base lines name it, naming each dependent's move to place first, which sets its Base to
    the default branch, and on cancel each dependent's cancel."""
    if not dependents:
        return
    one = len(dependents) == 1
    where = f"--epic {fix_ref(names, place)}" if place else "--backlog"
    fixes = "run " + ", then ".join(f"`epc plan move {fix_ref(names, (other.repo, other.number))} {where}`"
                                    for other in dependents)
    if cancelling:
        fixes += ", or run " + ", then ".join(
            f"`epc plan cancel {fix_ref(names, (other.repo, other.number))} --reason <text>`" for other in dependents)
    default = session.default_branch(issue.repo)
    stacked = ", ".join(other.reference for other in dependents)
    raise items.Failure(f"the Base {'line' if one else 'lines'} of {stacked} {'names' if one else 'name'} "
                        f"{issue.reference}; unstack {'the feature' if one else 'each feature'} first, "
                        f"{'its Base' if one else 'their Bases'} becoming {default}: {fixes}")


def epics_held(session, issue):
    """The epics, (owner/repo, number), issue's Epic line and its open milestone name, the Epic line's
    first."""
    found = {}
    for ref in (epic_held(issue), tracking.epic_of(session, issue)):
        if ref is not None:
            found.setdefault(key(ref), ref)
    return list(found.values())


def moving(session, issue, place, before, dependents=(), names=None):
    """The Moving of issue to place, an epic's (owner/repo, number), or None for the backlog, ahead of
    the sub-issue before where given; dependents the open features whose Base line names it. Refuses a
    PR or an issue by an author outside the core trust level as the epic, a repo without the epic's milestone,
    a --before naming the feature or no sub-issue of the epic, on a move to the backlog or another epic
    a dependent outside place's sub-issues, within its own epic an order placing the feature ahead of
    its Base's, and an order placing it after a dependent, naming the dependent's move to last where it
    sits ahead of the feature's Base."""
    held = epics_held(session, issue)
    within = place is not None and bool(held) and key(held[0]) == key(place)
    left = [ref for ref in held if place is None or key(ref) != key(place)]
    holders = [ref for ref in left if issue.key in {sub.key for sub in session.sub_issues(*ref)}]
    base = None if within else session.default_branch(issue.repo)
    if place is None:
        check_dependents(session, issue, dependents, names, None)
        return Moving(left, holders, None, [], None, base, BACKLOG)
    if key(place) == issue.key:
        raise items.Failure(f"--epic {named(place)} names the feature it moves; name its epic")
    target = epic.epic_issue(session, *place)
    milestone = milestone_of(session, issue.repo, place, issue.reference, "")
    subs = session.sub_issues(*place)
    if not within:
        joined = {sub.key for sub in subs}
        check_dependents(session, issue, [other for other in dependents if other.key not in joined], names, place)
    ahead = None
    if before is not None:
        ahead = next((sub for sub in subs if sub.key == key(before) != issue.key), None)
        if ahead is None:
            raise items.Failure(f"--before {named(before)} names no other sub-issue of {named(place)}; name one of "
                                f"its sub-issues besides {issue.reference}")
    order = [sub.key for sub in subs if sub.key != issue.key]
    order.insert(order.index(ahead.key) if ahead else len(order), issue.key)
    based = base_key(session, issue) if within else None
    if based in order and order.index(based) > order.index(issue.key):
        raise items.Failure(f"--before {named(before)} places {issue.reference} ahead of its Base {named(based)} among "
                            f"{named(place)}'s sub-issues; name a sub-issue after {named(based)}, or drop --before")
    behind = sorted((other for other in dependents if other.key in order[:order.index(issue.key)]),
                    key=lambda other: order.index(other.key))
    if behind:
        first = behind[0]
        placing = f"--before {named(before)}" if before else "a move to last"
        whose = "whose Base line names" if len(behind) == 1 else "whose Base lines name"
        stacked = ", ".join(other.reference for other in behind)
        said = (f"{placing} places {issue.reference} after {stacked}, {whose} {issue.reference}, among "
                f"{named(place)}'s sub-issues")
        first_ref = fix_ref(names, (first.repo, first.number))
        if based in order and order.index(first.key) < order.index(based):
            raise items.Failure(f"{said}, {first.reference} ahead of {issue.reference}'s Base {named(based)}; run "
                                f"`epc plan move {first_ref} --epic {fix_ref(names, place)}`")
        raise items.Failure(f"{said}; run `epc plan move {fix_ref(names, (issue.repo, issue.number))} "
                            f"--epic {fix_ref(names, place)} --before {first_ref}`")
    status = BACKLOG if target.status == BACKLOG else TODO
    if within and not left and issue.status in KEPT:
        status = issue.status
    return Moving(left, holders, milestone, subs, ahead, base, status)


def in_place(subs, issue, ahead):
    """Whether issue sits among subs ahead of ahead's, else last."""
    keys = [sub.key for sub in subs]
    if issue.key not in keys:
        return False
    at = keys.index(issue.key) + 1
    return keys[at:at + 1] == [ahead.key] if ahead else at == len(keys)


def moved_body(text, epic_ref, base):
    """text with the Epic line naming epic_ref, none for None, and where base is given the Base line
    naming it."""
    lines, newline = body.lines_of(text)
    text = with_epic("\n".join(lines), epic_ref)
    index = base_index(text)
    if base is not None and (index is None or base_branch(text) != base):
        line = f"- Base: `{base}`"
        if index is None:
            text = tracking.with_line(text, BASE_LINE, line)
        else:
            held = text.split("\n")
            held[index] = line
            text = "\n".join(held)
    return text.replace("\n", newline)


def write_move(session, issue, place, found, names, rerun, out):
    """Writes the move found of issue to place, an epic or None for the backlog: the body's Epic and
    Base lines, then the sub-issue, milestone and status, then the lists of each epic it leaves or
    joins. A failure names its step, rerun and each epic left to refresh; tracking.Owned stops it as
    it is."""
    refreshed, step = [], "its Epic and Base lines"
    try:
        session.edit_body(issue.repo, issue.number,
                          lambda text: moved_body(text, place and short(*place, issue.repo), found.base))
        step = "its sub-issue"
        for ref in found.holders:
            session.remove_sub_issue(*ref, issue)
        if place is not None and not in_place(found.subs, issue, found.ahead):
            if issue.key in {sub.key for sub in found.subs}:
                session.remove_sub_issue(*place, issue)
            session.add_sub_issue(*place, issue, found.ahead)
        step = "its milestone"
        if found.milestone is None and issue.milestone:
            session.clear_milestone(issue.repo, issue.number)
        elif found.milestone is not None and issue.milestone != found.milestone.title:
            session.set_milestone(issue.repo, issue.number, found.milestone.number)
        put_status(session, issue, found.status, rerun, out)
        for ref in [*found.left, *([place] if place else [])]:
            step = f"the lists of {named(ref)}"
            epic.refresh(session, *ref, epic.served_repos(names), out)
            refreshed.append(ref)
    except tracking.Owned:
        raise
    except (provider.HostError, items.Failure) as error:
        later = [f", then `epc epic refresh {fix_ref(names, ref)}`" for ref in found.left if ref not in refreshed]
        raise items.Failure(f"{issue.reference}: {step} failed: {error}; run `{shlex.join(rerun)}` again{''.join(later)}") \
            from None


def check_local(ws, name, branch):
    """Refuses a worktree of ws's repo name on branch or a task branch of it, naming the removal of
    each task's, then of the feature's."""
    primary = layout.path(ws, name)
    if not (primary / ".git").exists():
        return
    prefix = task_branch(branch, "")
    found = sorted((entry for entry in worktree.worktrees(primary)
                    if entry.branch == branch or (entry.branch or "").startswith(prefix)),
                   key=lambda entry: entry.branch == branch)
    if not found:
        return
    fixes = []
    for entry in found:
        if entry.branch != branch:
            folder = entry.branch[len(prefix):]
            task = layout.folder_task(folder)
            if folder == worktree.MERGE_TASK:
                fixes.append(worktree.abort_fix(branch))
            elif task is not None:
                fixes.append(f"epc worktree remove {task}" + (f" {shlex.quote(branch)}" if layout.task_issue(task) == 0
                                                              else ""))
    fixes += [f"epc worktree remove {shlex.quote(branch)}"] * any(entry.branch == branch for entry in found)
    paths = ", ".join(entry.path for entry in found)
    raise items.Failure(f"{paths} {'holds' if len(found) == 1 else 'hold'} {branch} or its tasks; first run "
                        + ", then ".join(f"`{fix}`" for fix in fixes))


def held_repo(names, repo):
    """The name of the workspace repo whose origin is repo; None outside a workspace or for none."""
    return next((name for name, own in (names or {}).items() if own and own.lower() == repo.lower()), None)


def move(text, epic_text=None, before=None, backlog=False, cwd=".", out=sys.stdout):
    """epc plan move; the exit status."""
    if backlog == (epic_text is not None):
        raise items.Failure(f"name the epic, or pass --backlog: {MOVE_USAGE}")
    if backlog and before is not None:
        raise items.Failure("--before places features among an epic's sub-issues; drop --before, or name the epic in "
                            "place of --backlog")
    host, repo, number = items.resolve(text, None, cwd)
    target = epic_text and items.resolve(epic_text, None, cwd)[1:]
    before = before and item_ref(before, target[0])
    root = layout.find_workspace(Path(cwd))
    names = epic.workspace_names(root, host)
    rerun = ["epc", "plan", "move", fix_ref(names, (repo, number)),
             *(["--epic", fix_ref(names, target)] if target else ["--backlog"]),
             *(["--before", fix_ref(names, before)] if before else [])]
    try:
        session = provider.session_of(host)
        issue, branch = feature_of(session, (repo, number), names)
        if issue.state != "open":
            raise items.Failure(f"{issue.reference} is closed; a move takes an open feature issue: run "
                                f"`gh issue reopen {issue.number} -R {issue.repo}`")
        found = moving(session, issue, target, before, dependents_of(session, issue, branch), names)
        if found.base is not None or found.left:
            check_open_pull(session, issue, branch)
            name = held_repo(names, issue.repo)
            if name:
                check_local(config.load_workspace(root), name, branch)
        write_move(session, issue, target, found, names, rerun, out)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    print(f"{issue.reference} moved to {named(target) if target else 'the backlog'}", file=out)
    return 0


def cancel(text, reason, cwd=".", out=sys.stdout):
    """epc plan cancel; the exit status."""
    held = items.one_line(reason, "--reason", "why the feature ends")
    host, repo, number = items.resolve(text, None, cwd)
    root = layout.find_workspace(Path(cwd))
    names = epic.workspace_names(root, host)
    rerun = ["epc", "plan", "cancel", fix_ref(names, (repo, number)), "--reason", held]
    try:
        session = provider.session_of(host)
        issue, branch = feature_of(session, (repo, number), names)
        if issue.state != "open":
            print(f"{issue.reference} is closed, already", file=out)
            return 0
        check_open_pull(session, issue, branch)
        check_dependents(session, issue, dependents_of(session, issue, branch), names, None, cancelling=True)
        merged = next((pull for pull in session.head_pulls(issue.repo, branch, "closed")
                       if pull.state == "merged" and membership.belongs(session, pull, issue)), None)
        if merged is not None:
            fix = f"`gh issue close {issue.number} -R {issue.repo}`"
            if body.pending(issue.body):
                fix = (f"`epc issue needs {fix_ref(names, (issue.repo, issue.number))} --done <name>`, "
                       f"then {fix}")
            raise items.Failure(f"{merged.reference}, the PR of {branch}, merged; its feature landed: run {fix}")
        name = held_repo(names, issue.repo)
        ws = config.load_workspace(root) if name else None
        local = name is not None and (layout.path(ws, name) / ".git").exists()
        dropping = worktree.discarding(ws, name, branch, shlex.join(rerun)) if local else None
        found = moving(session, issue, None, None)
    except provider.HostError as error:
        raise items.Failure(str(error)) from None
    write_move(session, issue, None, found, names, rerun, out)
    items.comment_reason(session, issue, held, shlex.join(rerun), out)
    if local:
        failed = worktree.discard(ws, name, branch, dropping, shlex.join(rerun))
        if failed:
            raise items.Failure("; ".join(failed))
    try:
        session.close_issue(issue.repo, issue.number, "not_planned")
    except provider.HostError as error:
        raise items.Failure(f"{issue.reference}: its close failed: {error}; run `{shlex.join(rerun)}` again") from None
    print(f"{issue.reference} closed as not planned", file=out)
    return 0
