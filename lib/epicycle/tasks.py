"""epc task add, edit, block, unblock, start, finish, cancel and view: a task's line under `## Tasks` of
its feature issue and its section `## <repo>#<n>.<k> <title>`, the line's forms as
lib/epicycle/tracking.py reads them, and its task worktree.

Add lists `- [ ] <repo>#<n>.<k> <title>: Planned`, k after the largest of the issue's tasks of the
repo, struck ones included: below the line of --after, else the last task line; with --file, the
task's section holding the file's text goes after the section of --after, else the last task
section, else at the body's end. Edit rewrites the title in a task's line and heading, and its
section's text, keeping its status; block sets the status `Blocked by #<m>`; unblock sets
`In progress (`<task branch>`)` where the repo's primary checkout holds the task branch, else
Planned. A checked task, a cancelled one and a patch's task, which has no line, are refused.

Start reads the feature branch from the title of the task's issue, a given branch checked against
it, and adds the task worktree from the branch's head (worktree.add_task), its line In progress; a
given branch starts it where the issue goes unread, warning, its waits unread. A Planned task waits for each
task its section's `- **Waits for**: <task>, …` names, its line read on its own feature issue, open or
closed, in any repo of the workspace: start refuses while one's line is unchecked or struck, and, origin
fetched, while a branch of the feature's stack (its open Base, each open Base below it, the repo's base
branch) holds the work of an awaited task of its repo, its line's commit or its merged feature's merge
commit, that the feature branch lacks, naming the epc worktree merge steps. A task In progress starts
with its waits unread. With the agents' app it refuses a feature whose Owner line names another bot,
and a task In progress whose task branch the workspace lacks, which --take starts from the branch's
head, its line as it stands. Finish lands it (worktree.land_task); a landed task, its trailer on the
feature branch or origin's, lands nothing again (worktree.finish_landed). Cancel drops its task
worktree and branch (worktree.discard), then strikes its line `- ~~<task> <title>~~: Cancelled:
<reason>`. A patch's task, <repo>#0.1, has no issue: its branch is given, else read from its one task
folder; its first landing opens its PR holding the sections of --file and the Epic line of --epic;
its cancel comments the reason on its PR closed unmerged and drops the patch's worktrees and
branches with the task's.

View prints a task's context in one read: its line, feature issue, open or closed, base and waits, its
worktree, task branch and review range since its last recorded round, its section, its task review's
rounds and the Decisions of its feature and epic; a checked task's commit in place of its worktree. A
patch's task prints its worktree, branch and range, its PR and the Decisions of the epic the PR
names. Text of authors outside the core trust level is left out.

Usage: epc task add (<item> | <branch>) [--after <task>] --title <title> [--file <section>]
       epc task edit <task> [--title <title>] [--file <section>]
       epc task block <task> <item>
       epc task unblock <task>
       epc task start <task> [<feature branch>] [--take]
       epc task finish <task> [<branch>] [-m <message>] [--file <sections>] [--epic <item>]
       epc task cancel <task> [<branch>] --reason <text>
       epc task view <task> [<branch>]

Environment: those of epicycle.provider.
"""

import re
import shlex
import subprocess
import sys
from pathlib import Path


from . import body, commit_message, config, epic, items, layout, membership, provider, tracking, worktree
from .branches import default_base, has_ref, task_branch
from .items import Edit
from .workspace import Failure, git
from .worktree import chosen_repos, item_of, item_repo, task_repo_named

# A task section's heading: its task, its title.
HEADING = re.compile(r"##\s+([^\s:]+#\d+\.\d+)(?:\s+(.*?))?\s*")
BLOCKED = "Blocked by "
CANCELLED = "Cancelled: "
# A task section's line naming the tasks that land before it starts.
WAITS = re.compile(r"-\s+\*\*Waits for\*\*:\s*(.*)")
# The values of a Waits for field that name no task.
NO_WAITS = ("none", "nothing")
# A feature file's name of a sibling feature's task before posting: `<branch>` task <k>.
SIBLING = re.compile(r"`[^`]+`\s+task\s+\d+")


def title_of(title):
    return items.one_line(title, "--title", "the task's title")


def section_text(path):
    """The lines of the section file at path, blank lines at either end dropped; refuses an
    unreadable or empty file and one holding a # or ## heading outside a fenced block."""
    text = items.file_text(path, "the task's section")
    lines = body.trimmed(text.replace("\r\n", "\n").split("\n"))
    for index in body.unfenced(lines):
        if body.HEADING.match(lines[index]):
            raise Failure(f"--file {path} holds the heading {lines[index].strip()!r}; the task's heading is epc's: "
                          "make it ### or lower")
    return lines


def task_sections(lines):
    """task -> (the index of its section's heading, the index the next section opens at)."""
    starts = [index for index in body.unfenced(lines) if body.HEADING.match(lines[index])]
    out = {}
    for at, start in enumerate(starts):
        match = HEADING.fullmatch(lines[start].rstrip())
        if match and match.group(1) not in out:
            out[match.group(1)] = start, starts[at + 1] if at + 1 < len(starts) else len(lines)
    return out


def heading(task, title):
    return f"## {task} {title}"


def with_block(lines, at, block):
    """lines with block at index at, one blank line apart from the text either side."""
    head, tail = body.trimmed(lines[:at]), body.trimmed(lines[at:])
    return head + ([""] if head else []) + block + ([""] + tail if tail else [])


def put_section(lines, task, title, text, after=None):
    """lines with the section of task holding text: in place of its section's text, else after the
    section of after, else after the last task section, else at the end."""
    sections = task_sections(lines)
    if task in sections:
        start, end = sections[task]
        return lines[:start + 1] + ["", *text] + ([""] if end < len(lines) else []) + lines[end:]
    if after in sections:
        at = sections[after][1]
    elif sections:
        at = max(end for _, end in sections.values())
    else:
        at = len(lines)
    return with_block(lines, at, [heading(task, title), "", *text])


class Body:
    """A body's lines kept with its newline and final line end."""

    def __init__(self, text):
        self.lines, self.newline = body.lines_of(text)
        self.ending = len(self.lines) > 1 and self.lines[-1] == ""
        if self.ending:
            self.lines.pop()

    def text(self):
        return self.newline.join(self.lines + ([""] if self.ending else []))


def listed(entries):
    return ", ".join(entries) or "none"


def entry(text, reference, task, item):
    """(index, title, rank, status) of the line of task in text, an empty status read as its rank's
    word (tracking.status_of); refuses a task without one. item: the feature issue as a fix names it."""
    entries = tracking.task_entries(body.lines_of(text)[0])
    if task not in entries:
        raise ValueError(f"{reference} lists no task {task}; its tasks: {listed(entries)}; run "
                         f"`epc task add {item} --title <title>`")
    index, title, rank, status = entries[task]
    return index, title, rank, tracking.status_of(rank, status)


def open_entry(text, reference, task, item, verb):
    """entry of task, refusing a checked task, naming its commit, and a cancelled one."""
    found = entry(text, reference, task, item)
    if found[2] == tracking.DONE:
        landed = "" if found[3] == "checked" else f", landed as {found[3]}"
        raise ValueError(f"{task} is checked{landed}; a landed task stays: for more work, run "
                         f"`epc task add {item} --title <title>`")
    if found[2] == tracking.CANCELLED:
        raise ValueError(f"{task} is {found[3]}; nothing to {verb}: for its work, run "
                         f"`epc task add {item} --title <title>`")
    return found


def added(text, reference, repo, number, title, section, after):
    """(text with the Planned line of the new task and its section, the task). Refuses a title an
    open task's line holds, naming that task: a rerun after a lost answer names the task added."""
    entries = tracking.task_entries(body.lines_of(text)[0])
    prefix = f"{repo}#{number}."
    held = [task for task, (_, held_title, rank, _) in entries.items()
            if task.startswith(prefix) and held_title == title and rank in (tracking.PLANNED, tracking.STARTED)]
    if held:
        raise ValueError(f"{reference} lists the open task {held[0]} {title}; run "
                         f"`epc task edit {held[0]} --file <section>`, or pass another title")
    task = f"{repo}#{number}.{tracking.next_number(text, repo, number)}"
    if after is None:
        newline = body.lines_of(text)[1]
        put = tracking.put(text, task, tracking.PLANNED, "Planned", title)
        text = put + newline if text.endswith(newline) and not put.endswith(newline) else put
    else:
        if after not in entries:
            raise ValueError(f"{reference} lists no task {after}; its tasks: {listed(entries)}; pass one of its tasks")
        held = Body(text)
        lines, below = held.lines, entries[after][0] + 1
        while below < len(lines) and lines[below].strip() and lines[below][:1].isspace():
            below += 1
        lines[below:below] = [tracking.render(task, title, tracking.PLANNED, "Planned")]
        text = held.text()
    if section is not None:
        held = Body(text)
        held.lines = put_section(held.lines, task, title, section, after)
        text = held.text()
    return text, task


def edited(text, reference, task, item, title, section):
    """text with title, where given, the title of task in its line and heading, and its section
    holding section."""
    index, held_title, rank, status = open_entry(text, reference, task, item, "edit")
    held = Body(text)
    sections = task_sections(held.lines)
    if title is not None:
        held.lines[index] = tracking.render(task, title, rank, status)
        if task in sections:
            held.lines[sections[task][0]] = heading(task, title)
    if section is not None:
        held.lines = put_section(held.lines, task, held_title if title is None else title, section)
    return held.text()


def with_status(text, reference, task, item, status, verb):
    """text with the status of task's line status, a task Planned or In progress."""
    index, title, rank, _ = open_entry(text, reference, task, item, verb)
    held = Body(text)
    held.lines[index] = tracking.render(task, title, rank, status)
    return held.text()


def write(session, issue, edit, rerun):
    """Writes edit into issue's body; whether it wrote. rerun: the command running again once the host
    answers."""
    try:
        return session.edit_body(issue.repo, issue.number, edit)
    except provider.HostError as error:
        raise Failure(f"{issue.reference}: its task lines went unwritten: {error}; run `{rerun}` again") from None


def patch_refusal(ws, repo, task):
    """The refusal of task, a patch's, naming the steps giving its patch a feature issue: the patch of
    its one task folder, else of the one branch where it landed without a feature issue; several name
    <branch>. Where only features hold its landings, it names each feature's task."""
    found = worktree.task_features(ws, repo, task)
    if len(found) == 1:
        fix = tracking.patch_fix(ws, repo, found[0], held=True)
    elif found:
        fix = tracking.patch_fix(ws, repo, held=True)
    else:
        patches, features = tracking.landed_patches(ws, repo)
        if not patches and features:
            adds = "run " + ", or ".join(f"`epc task add {tracking.fix_item(ws, issue)} --title <title>`"
                                          for _, issue in features)
            if len(features) == 1:
                branch, issue = features[0]
                return f"{task} of {branch} is {repo}#{issue.number}.1 of {issue.reference}, landed; for more work, " \
                    + adds
            held = ", ".join(f"{branch} as {repo}#{issue.number}.1 of {issue.reference}" for branch, issue in features)
            return f"{task} landed on the features {held}; for more work, {adds}"
        fix = tracking.patch_fix(ws, repo, patches[0], landed=True, held=False) if len(patches) == 1 else \
            tracking.patch_fix(ws, repo, landed=bool(patches) or None, held=False)
    return f"{task} is a patch's task, which has no line; {fix}"


def task_issue(ws, task, rerun):
    """(repo, issue number, session, the feature issue, its branch) of the task id task; refuses a
    patch's task. rerun: the command a read that fails names to run again."""
    repo = task_repo_named(ws, task)
    number = layout.task_issue(task)
    if number == 0:
        raise Failure(patch_refusal(ws, repo, task))
    return (repo, number, *tracking.feature_issue(ws, repo, number, command=None, rerun=rerun))


def feature_repo(ws, text, named, cwd):
    """The repo of the feature text names: an <owner>/<repo>#<n>'s, else the repo holding cwd,
    else ws's one repo."""
    if named is not None and named[1] is not None:
        return item_repo(ws, text, named, [], cwd)
    here = layout.place(ws, cwd).repo
    if here is None and len(ws.repos) != 1:
        raise Failure(f"{text} names a feature of the repo holding the current directory; run `epc task add` in a "
                      f"checkout of its repo, of {', '.join(ws.repos) or 'none'}")
    return chosen_repos(ws, [here or next(iter(ws.repos))], cwd)[0]


def add_command(feature, title, path, after):
    """The epc task add of feature with the given title, section file path and after, as a fix names it."""
    flags = [*(["--title", title] if title else []), *(["--file", str(path)] if path else []),
             *(["--after", str(after)] if after else [])]
    return "epc task add " + shlex.join([feature, *flags])


def add(feature, title, path=None, after=None, cwd=None, out=sys.stdout):
    """Lists a new Planned task on the feature issue feature names, an item or its branch, with
    its section of the file at path; prints the task. The exit status."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    title = title_of(title)
    section = section_text(path) if path is not None else None
    named = item_of(feature)
    repo = feature_repo(ws, feature, named, cwd)
    if named is not None:
        session, issue, _ = tracking.feature_issue(ws, repo, named[2], named[1] is None, "task add",
                                                         rerun=add_command(feature, title, path, after))
    else:
        host, own = tracking.served(ws, repo)
        if host is None:
            raise Failure(f"the origin of {repo} is on a host epc has no provider for; {tracking.NO_PROVIDER}")
        try:
            session = provider.session_of(host)
            issue = tracking.Issues(session, [own]).feature(feature, own)
        except provider.HostError as error:
            raise Failure(f"the feature issue of {feature} went unread: {error}; run `{add_command(feature, title, path, after)}` "
                          "again once the host answers") from None
        if issue is None:
            raise Failure(f"{feature} has no feature issue in {own}: a patch's one task is "
                          f"{tracking.patch_task(repo)}; {tracking.patch_fix(ws, repo, feature)}")
    edit = Edit(None, added, issue.reference, repo, issue.number, title, section, after)
    write(session, issue, edit, add_command(feature, title, path, after))
    print(edit.result[0], file=out)
    return 0


def edit(task, title=None, path=None, cwd=None, out=sys.stdout):
    """Rewrites the title and section of task, keeping its status. The exit status."""
    if title is None and path is None:
        raise Failure("pass --title <title>, --file <section> or both")
    title = title_of(title) if title is not None else None
    section = section_text(path) if path is not None else None
    ws = worktree.load(cwd)
    again = "epc task edit " + shlex.join([task, *(["--title", title] if title is not None else []),
                                           *(["--file", str(path)] if path is not None else [])])
    _, _, session, issue, _ = task_issue(ws, task, again)
    item = tracking.fix_item(ws, issue)
    wrote = write(session, issue, Edit(None, edited, issue.reference, task, item, title, section), again)
    print(f"{issue.reference} task {task}: {'edited' if wrote else 'already as given'}", file=out)
    return 0


def blocker(item, task, issue):
    """The reference of item, as its Blocked by status names it: #<m> in issue's repo. Refuses
    issue, task's own feature issue."""
    named = item_of(item)
    if named is None:
        raise Failure(f"{item!r} names no item: give <n>, <owner>/<repo>#<n> or the item's URL")
    _, own, number = named
    if own is None or own.lower() == issue.repo.lower():
        if number == issue.number:
            raise Failure(f"{item} is {issue.reference}, the feature issue of {task}; name the issue that blocks {task}")
        return f"#{number}"
    return f"{own}#{number}"


def block(task, item, cwd=None, out=sys.stdout):
    """Sets the status of task's line `Blocked by <item>`. The exit status."""
    ws = worktree.load(cwd)
    again = shlex.join(["epc", "task", "block", task, item])
    _, _, session, issue, _ = task_issue(ws, task, again)
    status = BLOCKED + blocker(item, task, issue)
    item = tracking.fix_item(ws, issue)
    wrote = write(session, issue, Edit(None, with_status, issue.reference, task, item, status, "block"),
                  again)
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def unblock(task, cwd=None, out=sys.stdout):
    """Sets the status of task's blocked line In progress where the workspace holds its task
    branch, else Planned. The exit status."""
    ws = worktree.load(cwd)
    repo, _, session, issue, branch = task_issue(ws, task, f"epc task unblock {task}")
    item = tracking.fix_item(ws, issue)
    held = has_ref(layout.path(ws, repo), f"refs/heads/{task_branch(branch, task)}")
    status = tracking.started(branch, task) if held else "Planned"

    def unblocked(text):
        found = open_entry(text, issue.reference, task, item, "unblock")
        if not found[3].startswith(BLOCKED):
            raise ValueError(f"{task} reads {found[3]}, no Blocked by; nothing to unblock")
        return with_status(text, issue.reference, task, item, status, "unblock")

    write(session, issue, Edit(None, unblocked), f"epc task unblock {task}")
    print(f"{issue.reference} task {task}: {status}", file=out)
    return 0


def unread_note(error, task, then, command, also=""):
    """The line naming the feature issue of task that went unread, error a tracking.Unread; then:
    what goes on unchecked; command: the epc command redoing it; also: what went unread with it."""
    rerun = f": run `{command}` again once the host answers" if error.host else ""
    return f"epc: {error.reference} went unread: {error.reason}{also}; {then} unchecked{rerun}"


def titled_refusal(issue, task, titled, branch):
    if branch is not None and branch != titled:
        raise Failure(f"{issue.reference}, the issue of {task}, names the branch {titled} in its title; "
                      f"pass {titled} or no branch")


def blocked(task, status):
    if status.startswith(BLOCKED):
        raise Failure(f"{task} is {status}; once it clears, run `epc task unblock {task}`")


def start_issue(ws, repo, task, branch):
    """(session, the feature issue, its branch) of task, a given branch checked against the issue's
    title; None where the issue goes unread and branch is given, warning. Refuses an issue unread
    without branch."""
    try:
        session, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None)
    except tracking.Unread as error:
        if branch is None:
            rerun = f"run `epc task start {task}` again once the host answers, or " if error.host else ""
            raise Failure(f"{error.reference} went unread: {error.reason}; {rerun}run "
                          f"`epc task start {task} <feature branch>`") from None
        print(unread_note(error, task, f"{task} goes on {branch}", f"epc task start {task} {shlex.quote(branch)}",
                          f", and with it the Waits for of {task}"), flush=True)
        return None
    titled_refusal(issue, task, titled, branch)
    return session, issue, titled


class WaitError(Exception):
    """An entry of a Waits for that names no task to wait for, or whose task went unread (unread)."""

    def __init__(self, why, unread=False):
        super().__init__(why)
        self.why, self.unread = why, unread


def waits_for(lines, task):
    """The entries of the `- **Waits for**:` field of the section of task in lines, its indented
    continuation lines included; [] without one or where it holds none or nothing, in any case."""
    held = task_sections(lines).get(task)
    if held is None:
        return []
    for index in body.unfenced(lines):
        match = WAITS.fullmatch(lines[index].rstrip()) if held[0] < index < held[1] else None
        if match:
            text, below = [match.group(1)], index + 1
            while below < held[1] and lines[below].strip() and lines[below][:1].isspace():
                text.append(lines[below].strip())
                below += 1
            return [part.strip() for part in " ".join(text).split(",")
                    if part.strip() and part.strip().rstrip(".").lower() not in NO_WAITS]
    return []


def read_wait(ws, task, named, read):
    """(the repo, the feature_issue answer, rank and status) of named, a task the Waits for of task
    names, its line read on its feature issue, open or closed. read: (repo, issue number) -> its
    feature_issue answer, filled as it reads. Raises WaitError."""
    if SIBLING.fullmatch(named):
        raise WaitError("a sibling's task by its branch; write its task id")
    match = layout.TASK.fullmatch(named)
    if match is None:
        raise WaitError(f"no task id of the form {layout.TASK_FORM}")
    if named == task:
        raise WaitError("the task itself")
    if match["repo"] not in ws.repos:
        raise WaitError(f"no repo of the workspace, which holds {', '.join(ws.repos)}")
    repo, number = match["repo"], layout.task_issue(named)
    if number == 0:
        raise WaitError("a patch's task, which has no line")
    if (repo, number) not in read:
        try:
            read[repo, number] = tracking.feature_issue(ws, repo, number, command=None, closed=True)
        except tracking.Unread as error:
            raise WaitError(f"{error.reference} went unread: {error.reason}", unread=error.host) from None
        except Failure as error:
            raise WaitError(str(error).split("; ")[0]) from None
    issue = read[repo, number][1]
    entries = tracking.task_entries(body.lines_of(issue.body)[0])
    if named not in entries:
        raise WaitError(f"{issue.reference} holds no line for {named}")
    return repo, read[repo, number], *entries[named][2:]


def wait_status(rank, status):
    """The status of an awaited task's line as start and view name it."""
    if rank == tracking.DONE:
        return "landed" if status in ("", "checked") else f"landed as {status}"
    return tracking.status_of(rank, status)


def waits_line(ws, repo, task, found):
    """The line of task's view naming each task its Waits for names with its status; None for none."""
    read = {(repo, found[1].number): found}
    shown = []
    for named in waits_for(body.lines_of(found[1].body)[0], task):
        try:
            shown.append(f"{named} ({wait_status(*read_wait(ws, task, named, read)[2:])})")
        except WaitError as error:
            shown.append(f"{named} ({error.why})")
    return f"waits for: {', '.join(shown)}" if shown else None


def hold_waits(ws, repo, task, found, rerun):
    """Refuses task, Planned, until each task its Waits for names has landed: an unchecked or struck
    line refuses naming each with its status; an entry naming no task to wait for, epc task edit; a read
    gone unread, rerun. An awaited task of repo holds its work in its line's commit, or once its feature
    issue closed and its PR merged, that PR's merge commit. Where a wait of repo belongs to another
    feature, origin is fetched, as epc worktree merge fetches it; where a branch of the feature's stack
    holds that commit and the feature branch lacks it, refuses naming the merges, a stack's lower
    branches first. found: the feature_issue answer of task's issue."""
    session, issue, branch = found
    read, waits = {(repo, issue.number): found}, []
    replan = f"run `epc task edit {task} --file <section>` to re-plan the task"
    for named in waits_for(body.lines_of(issue.body)[0], task):
        try:
            waits.append((named, *read_wait(ws, task, named, read)))
        except WaitError as error:
            if error.unread:
                raise Failure(f"{task} waits for {named}: {error.why}; run `{rerun}` again once the host answers") from None
            raise Failure(f"the Waits for of {task} names {named}: {error.why}; {replan}") from None
    unmet = [(named, rank, status) for named, _, _, rank, status in waits if rank != tracking.DONE]
    if unmet:
        shown = ", ".join(f"{named} ({wait_status(rank, status)})" for named, rank, status in unmet)
        struck = any(rank == tracking.CANCELLED for _, rank, _ in unmet)
        fix = replan if struck else f"run `{rerun}` once they land"
        raise Failure(f"{task} waits for {shown}; {fix}")
    primary = layout.path(ws, repo)
    feature = f"refs/heads/{branch}"
    if not has_ref(primary, feature) or all(held_repo != repo for _, held_repo, *_ in waits):
        return
    others = any(held_repo == repo and held_issue.key != issue.key for _, held_repo, (_, held_issue, _), *_ in waits)
    if others and worktree.has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        except Failure as error:
            raise Failure(f"{str(error).splitlines()[0]}; run `{rerun}` again once origin answers") from None
    lacking = []
    for named, held_repo, (held_session, held_issue, held_branch), _, status in waits:
        if held_repo != repo:
            continue
        commit = None
        if held_issue.key != issue.key and held_issue.state != "open":
            try:
                commit = merge_commit(held_session, held_issue, held_branch)
            except provider.HostError as error:
                raise Failure(f"the PRs of {held_branch}, which {task} waits on, went unread: {error}; run `{rerun}` "
                              "again once the host answers") from None
        commit = commit_of(primary, commit or status)
        if commit is not None and not worktree.is_ancestor(primary, commit, feature):
            lacking.append((named, commit))
    if not lacking:
        return
    stack = stack_of(session, issue, primary, repo, rerun)
    held, lowest = [], -1
    for named, commit in lacking:
        holders = [index for index, (_, ref) in enumerate(stack) if worktree.is_ancestor(primary, commit, ref)]
        if holders:
            held.append(named)
            lowest = max(lowest, holders[0])
    if not held:
        return
    chain = [branch, *(name for name, _ in stack[:lowest + 1])]
    named_repo = ["--repo", repo] if len(ws.repos) > 1 else []
    merges = ["`epc worktree merge " + shlex.join([chain[at], chain[at + 1], *named_repo]) + "`"
              for at in reversed(range(lowest + 1))]
    raise Failure(f"{branch} lacks the work of {', '.join(held)}, which {task} waits for and {stack[lowest][0]} "
                  f"holds; run {', then '.join(merges)}")


def merge_commit(session, issue, branch):
    """The merge commit of the newest merged PR of branch belonging to issue; None while none merged."""
    pulls = [pull for pull in session.head_pulls(issue.repo, branch)
             if pull.state == "merged" and membership.belongs(session, pull, issue)]
    return (pulls[-1].merge_commit_sha or None) if pulls else None


def commit_of(primary, name):
    """The commit name, hex digits, names in the repo of primary; None for another name or one it lacks."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", name):
        return None
    run = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{name}^{{commit}}"], cwd=primary,
                         capture_output=True, text=True, env=config.project_env())
    return run.stdout.strip() if run.returncode == 0 else None


def stack_of(session, issue, primary, repo, rerun):
    """(branch, ref) of each branch of the stack of issue's feature in the repo of primary, its Base, each
    Base below it, then the repo's base branch, each ref read as epc worktree merge reads it. A Base
    whose feature issue closed or whose PR merged (tracking.merged_base) gives way, as a Base the repo
    lacks does."""
    issues, names, seen, current = tracking.Issues(session, [issue.repo]), [], {issue.key}, issue
    try:
        while current is not None:
            named = tracking.base_named(issues, current)
            if named is None:
                break
            branch, found = named
            gone = found is not None and found.state != "open"
            if not gone:
                merged = tracking.merged_base(issues, issue.repo, primary, branch, found, frozenset(seen))
                gone, found = (True, merged[1]) if merged is not None else (False, found)
            if not gone:
                names.append(branch)
            current = found if found is not None and found.key not in seen else None
            if current is not None:
                seen.add(current.key)
    except provider.HostError as error:
        raise Failure(f"the Base of {current.reference} went unread: {error}; run `{rerun}` "
                      "again once the host answers") from None
    default = default_base(primary, repo)
    out = []
    for name in dict.fromkeys(names):
        if name == default[0]:
            continue
        try:
            out.append((name, worktree.base_of(primary, repo, name)[1]))
        except Failure:
            continue
    return out + [default]


def check_owner(session, issue, branch, going=None, rerun=None):
    """Refuses, with the agents' app, a feature whose issue's Owner line names another bot; the agents'
    bot unread warns with going, the caller's step going on, else refuses naming rerun: after an error
    naming its fix; else once the host answers."""
    try:
        held = tracking.other_owner(session, issue.body)
    except provider.HostError as error:
        if going is None:
            then = f"then run `{rerun}` again" if error.status in (200, 401) else f"run `{rerun}` again once the host answers"
            raise Failure(f"the agents' bot went unread: {error}; {then}") from None
        print(f"epc: the agents' bot went unread: {error}; {going}, its Owner line unchecked", flush=True)
        return
    if held is not None:
        raise Failure(tracking.owned_elsewhere(held, branch))


def check_elsewhere(ws, repo, task, branch, rank, status):
    """Refuses task In progress, its line naming its task branch, where the workspace lacks that branch,
    naming --take."""
    held = task_branch(branch, task)
    named = rank == tracking.STARTED and f"(`{held}`)" in status
    if named and not has_ref(layout.path(ws, repo), f"refs/heads/{held}"):
        raise Failure(f"{task} is {status} and this workspace lacks its task branch; leave the task, or at the "
                      f"user's word run `epc task start {task} --take` from the head of {branch}")


def start(task, branch=None, cwd=None, take=False):
    """Adds the task worktree of task on its feature branch, its line In progress; a Planned task waits
    for its Waits for (hold_waits). With the agents' app, refuses a feature another bot owns
    (check_owner) and a task In progress elsewhere (check_elsewhere), which take starts from the
    branch's head. The exit status."""
    ws = worktree.load(cwd)
    repo = task_repo_named(ws, task)
    found = None
    rerun = f"epc task start {task}" + (f" {shlex.quote(branch)}" if branch else "")
    if layout.task_issue(task) == 0:
        branch = branch or worktree.task_feature(ws, repo, task, f"epc task start {task} <branch>")
        tracking.check_patch(ws, repo, branch, task)
    else:
        found = start_issue(ws, repo, task, branch)
    if found is not None:
        session, issue, branch = found
        fix = tracking.fix_item(ws, issue)
        try:
            _, _, rank, status = open_entry(issue.body, issue.reference, task, fix, "start")
        except ValueError as error:
            raise Failure(str(error)) from None
        blocked(task, status)
        check_owner(session, issue, branch, f"{task} goes on {branch}")
        if rank == tracking.PLANNED:
            hold_waits(ws, repo, task, found, rerun)
        if not take and session.app():
            check_elsewhere(ws, repo, task, branch, rank, status)
    else:
        fix = shlex.join([branch] if len(ws.repos) == 1 else [branch, "--repo", repo])
    worktree.check_feature_folder(repo, branch, layout.path(ws, repo, branch), f"epc worktree add {fix}")
    failed = worktree.add_task(ws, repo, branch, task)
    if found is not None and (layout.path(ws, repo, branch, task) / ".git").exists():
        try:
            tracking.start(session, issue, branch, task)
        except tracking.Owned:
            tracking.owned_after(failed)
            raise
    if failed:
        raise Failure("; ".join(failed))
    return 0


def check_trailers(task, branch, message, path=None, epic_name=None):
    """Refuses a message whose last paragraph holds a Task: trailer, naming the message without it
    and a patch's given path and epic_name; a patch's task without path names --file <sections>."""
    if message is None:
        return
    lines = commit_message.message_lines(message, committed=True)
    blank = max((index for index, line in enumerate(lines) if not line.strip()), default=0)
    held = [line for line in lines[blank + 1:] if blank and commit_message.TASK_TRAILER.fullmatch(line)]
    if not held:
        return
    kept = "\n".join(lines[:blank + 1] + [line for line in lines[blank + 1:] if line not in held]).rstrip()
    shown = kept if "\n" not in kept else tracking.Placeholder("<the message without it>")
    fix = tracking.finish_command(task, branch, shown, tracking.SECTIONS if path is None else str(path), epic_name)
    raise Failure(f"the message holds the trailer `{held[0]}`, which epc adds; run `{fix}`")


def finish(task, message=None, branch=None, path=None, epic_name=None, cwd=None):
    """Lands task on its feature branch as one commit (worktree.land_task), the branch read as start
    reads it, else from the one task folder of a patch's task or of a task whose issue went unread,
    warning; a task whose trailer the branch or origin's holds lands nothing again
    (worktree.finish_landed). A patch's landing that opens its PR writes into it the sections of the
    file at path and the epic epic_name names (opening). Refuses a message holding a Task: trailer,
    path or epic_name for a feature's task, a cancelled or blocked task, a task yet to land without its
    task folder or without message. The exit status."""
    check_trailers(task, branch, message, path, epic_name)
    ws = worktree.load(cwd)
    repo = task_repo_named(ws, task)
    patch = layout.task_issue(task) == 0
    if not patch and (path is not None or epic_name is not None):
        raise Failure(f"--file and --epic write a patch's PR; {task} lands on a feature, whose PR takes its sections; "
                      "run `epc pr body <n> --file <sections>`")
    sections = items.Sections(path) if path is not None else None
    usage = tracking.finish_command(task, tracking.BRANCH, tracking.MESSAGE)
    start_fix = f"run `epc task start {task}`"
    issue = unread = None
    if not patch:
        try:
            _, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None)
        except tracking.Unread as error:
            branch = branch or worktree.task_feature(ws, repo, task, usage, start_fix)
            unread = error
        else:
            titled_refusal(issue, task, titled, branch)
            branch = titled
    else:
        branch = branch or worktree.task_feature(ws, repo, task, usage)
    if issue is not None:
        held = tracking.task_entries(body.lines_of(issue.body)[0]).get(task)
        if held is not None and held[2] == tracking.CANCELLED:
            raise Failure(f"{task} is {tracking.status_of(held[2], held[3])}; nothing to finish: for its work, run "
                          f"`epc task add {tracking.fix_item(ws, issue)} --title <title>`")
        if held is not None:
            blocked(task, held[3])
    commit = worktree.landed_commit(ws, repo, branch, task)
    if unread is not None:
        then = f"{task} lands on {branch}" if commit is None else f"{task} on {branch} stays"
        print(unread_note(unread, task, then, tracking.finish_command(task, branch)), flush=True)
    if commit is None and not (layout.path(ws, repo, branch, task) / ".git").exists():
        if issue is None and patch:
            start_fix = f"run `{shlex.join(['epc', 'task', 'start', task, branch])}`"
        raise Failure(f"no task folder holds {task} on {branch}; {start_fix}")
    if commit is None and message is None:
        raise Failure(f"{task} has yet to land; run "
                      f"`{tracking.finish_command(task, branch, tracking.MESSAGE)}`")
    found = opening(ws, repo, task, branch, sections, epic_name, landed=commit is not None) if patch else None
    if commit is not None:
        return worktree.finish_landed(ws, repo, task, branch, commit, found)
    return worktree.land_task(ws, task, message, branch, found)


def opening(ws, repo, task, branch, sections, epic_name, landed=False):
    """The tracking.Opening of the PR of branch, a patch's, that the landing of task opens, or its
    finish where landed: sections and the epic epic_name names; None where none opens. Refuses a PR to
    open without sections, sections or epic_name where none opens, an epic no open milestone names, a
    private repo's epic for a public repo's PR, and reads gone unread."""
    host, own = tracking.served(ws, repo)
    given = sections is not None or epic_name is not None
    if host is None:
        if given:
            raise Failure(f"the origin of {repo} is on a host epc has no provider for, so no PR opens; drop --file and "
                          "--epic")
        return None
    primary = layout.path(ws, repo)
    rerun = tracking.finish_command(task, branch, None if landed else tracking.MESSAGE, epic=epic_name)
    waits = "" if landed else "nothing landed: "
    named = None
    if epic_name is not None:
        named = membership.reference(epic_name, own)
        if named is None:
            raise Failure(f"--epic takes <n>, <owner>/<repo>#<n> or its URL: {epic_name!r}")
    try:
        session = provider.session_of(host)
        issue = tracking.Issues(session, [own]).feature(branch, own)
        pulls = [pull for pull in session.head_pulls(own, branch) if membership.feature_named(pull) is None]
        pull = membership.patch_pull(session, pulls, git("rev-parse", f"refs/heads/{branch}", cwd=primary))
    except provider.HostError as error:
        raise Failure(f"the PRs of {branch} went unread: {error}; {waits}run `{rerun}` again once the host "
                      "answers") from None
    held = issue or pull
    if held is not None and given:
        what, item = ("the feature issue", "<n>") if issue is not None else ("the PR", tracking.fix_item(ws, pull))
        raise Failure(f"{branch} has {what} {held.reference}, so the landing opens no PR; drop --file and --epic, then "
                      f"run `epc pr body {item} --file <sections>`")
    if held is not None:
        return None
    if sections is None:
        raise Failure(f"the landing of {task} opens the PR of {branch}; run `{rerun}"
                      + (" [--epic <n>]" if epic_name is None else "") + "`")
    if named is None:
        return tracking.Opening(None, sections)
    try:
        known = membership.key(named) in epic.milestone_epics(session, [own, named[0]])
        lined = tracking.epic_line(session, own, named)
    except provider.HostError as error:
        raise Failure(f"the epics of {own} went unread: {error}; {waits}run `{rerun}` again once the host "
                      "answers") from None
    if not known:
        repos = " or ".join(dict.fromkeys([own, named[0]]))
        raise Failure(f"--epic {epic_name} names no epic: no open milestone of {repos} holds the line "
                      f"Epic: {named[0]}#{named[1]}; pass the epic an open milestone names, or drop --epic")
    if not lined:
        raise Failure(f"--epic {epic_name} is a private repo's epic and {own} is public; drop --epic")
    return tracking.Opening(named, sections, epic_name)


def struck(text, reference, task, item, status):
    """text with the line of task struck through, its status status; a struck line stays. Refuses a
    checked task, naming the git revert of its commit."""
    index, title, rank, held = entry(text, reference, task, item)
    if rank == tracking.DONE:
        commit = "<commit>" if held == "checked" else held
        raise ValueError(f"{task} is checked, landed as {commit}; a landed task stays: to undo the task, run "
                         f"`git revert {commit}` in a task of its own")
    if rank == tracking.CANCELLED:
        return text
    lines = Body(text)
    lines.lines[index] = tracking.render(task, title, tracking.CANCELLED, status)
    return lines.text()


def cancel(task, reason, branch=None, cwd=None, out=sys.stdout):
    """Removes the task worktree and branch of task, their work dropped and the branch's head
    printed, then strikes its line with reason, its section kept; a struck line stays, its task's
    worktree and branch removed alike. With the agents' app, refuses before any removal a feature
    another bot owns (check_owner), and one whose Owner line the agents' bot, unread, leaves unchecked.
    A patch's task cancels as cancel_patch does. The exit status."""
    reason = items.one_line(reason, "--reason", "why the task ends")
    ws = worktree.load(cwd)
    repo = task_repo_named(ws, task)
    if layout.task_issue(task) == 0:
        return cancel_patch(ws, repo, task, reason, branch, out)
    rerun = cancel_command(task, branch, reason)
    session, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None, rerun=rerun)
    titled_refusal(issue, task, titled, branch)
    item = tracking.fix_item(ws, issue)
    status = CANCELLED + reason
    try:
        _, _, rank, held = entry(issue.body, issue.reference, task, item)
        struck(issue.body, issue.reference, task, item, status)
    except ValueError as error:
        raise Failure(str(error)) from None
    check_owner(session, issue, titled, rerun=rerun)
    failed = worktree.discard(ws, repo, titled, worktree.discarding(ws, repo, titled, rerun, task), rerun)
    if failed:
        raise Failure("; ".join(failed))
    if rank == tracking.CANCELLED:
        print(f"{issue.reference} task {task}: {held}, already", file=out)
        return 0
    wrote = write(session, issue, Edit(None, struck, issue.reference, task, item, status), rerun)
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def cancel_command(task, branch, reason):
    """The epc task cancel of task on branch, where given, with reason, as a fix names it."""
    return f"epc task cancel {task} " + shlex.join([*([branch] if branch else []), "--reason", reason])


def patch_pull(ws, repo, branch, rerun):
    """(the session, the patch's PR of branch closed unmerged) in ws's repo; (None, None) where its
    origin has no provider, (session, None) where it has no PR. Refuses PRs gone unread, a branch
    with a feature issue and an open or merged PR. rerun: the command running again once the host
    answers."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return None, None
    primary = layout.path(ws, repo)
    head = git("rev-parse", f"refs/heads/{branch}", cwd=primary) if has_ref(primary, f"refs/heads/{branch}") else None
    try:
        session = provider.session_of(host)
        issue = tracking.Issues(session, [own]).feature(branch, own)
        pulls = [pull for pull in session.head_pulls(own, branch) if membership.feature_named(pull) is None]
        pull = membership.patch_pull(session, pulls, head)
    except provider.HostError as error:
        raise Failure(f"the PRs of {branch} went unread: {error}; run `{rerun}` again once the host "
                      "answers") from None
    if issue is not None:
        raise Failure(f"{branch} has the feature issue {issue.reference}, which holds its tasks; run "
                      "`epc task cancel <task> --reason <text>`")
    if pull is not None and pull.state in ("open", "draft"):
        raise Failure(f"{pull.reference}, the PR of {branch}, is open; to re-plan the patch, run "
                      f"`epc plan add <epic> --pr {tracking.fix_item(ws, pull)}`")
    if pull is not None and pull.state == "merged":
        raise Failure(f"{pull.reference}, the PR of {branch}, merged; a landed task stays: run "
                      f"`epc worktree remove {shlex.quote(branch)}`")
    return session, pull


def cancel_patch(ws, repo, task, reason, branch, out):
    """Cancels task, a patch's, on branch, else on its one task folder's branch: where the patch's PR
    closed unmerged, comments reason on it unless a comment of the PR holds it, then removes the
    patch's worktrees and branches, their work dropped; without a PR, its task worktree and branch
    alone. The exit status."""
    branch = branch or worktree.task_feature(ws, repo, task, f"epc task cancel {task} <branch> --reason <text>")
    rerun = cancel_command(task, branch, reason)
    session, pull = patch_pull(ws, repo, branch, rerun)
    dropping = worktree.discarding(ws, repo, branch, rerun, None if pull else task)
    if pull is not None:
        items.comment_reason(session, pull, reason, rerun, out)
    failed = worktree.discard(ws, repo, branch, dropping, rerun)
    if failed:
        raise Failure("; ".join(failed))
    print(f"epc: cancelled {task} of {branch}", file=out)
    return 0


def view(task, branch=None, cwd=None, out=sys.stdout):
    """Prints the context of task, a feature's (feature_view) or a patch's (patch_view). The exit
    status."""
    ws = worktree.load(cwd)
    repo = task_repo_named(ws, task)
    try:
        if layout.task_issue(task) == 0:
            lines = patch_view(ws, repo, task, branch)
        else:
            lines = feature_view(ws, repo, task, branch)
    except provider.HostError as error:
        raise Failure(f"{error}; run `{shlex.join(['epc', 'task', 'view', task, *([branch] if branch else [])])}` "
                      "again once the host answers") from None
    print("\n".join(lines), file=out)
    return 0


def feature_view(ws, repo, task, branch):
    """The lines of task's context: its line, feature, base, waits, worktree, branch and range, section,
    task review rounds, and the feature's and the epic's Decisions."""
    from . import review
    session, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None, closed=True,
                                                    rerun=shlex.join(["epc", "task", "view", task,
                                                                      *([branch] if branch else [])]))
    titled_refusal(issue, task, titled, branch)
    fix = tracking.fix_item(ws, issue)
    try:
        index, _, rank, status = entry(issue.body, issue.reference, task, fix)
    except ValueError as error:
        raise Failure(str(error)) from None
    lines = Body(issue.body).lines
    end = index + 1
    while end < len(lines) and lines[end].strip() and lines[end][:1].isspace():
        end += 1
    issues = tracking.Issues(session, [issue.repo])
    base = tracking.base_branch(issues, issue, ws, repo)
    based = issues.feature(base, issue.repo)
    out = [*lines[index:end], f"feature: {issue.reference}, {titled}",
           f"base: {base}" + (f", {based.reference}" if based else "")]
    waits = waits_line(ws, repo, task, (session, issue, titled))
    out += [waits] if waits else []
    _, data, text = review.held_record(review.Review(session, issue, task, task, task=task))
    rounds = data["rounds"] if data else []
    if rank == tracking.DONE:
        out.append(f"commit: {'none recorded' if status == 'checked' else status}")
    elif rank != tracking.CANCELLED:
        missing = f"once it clears, run `epc task unblock {task}`" if status.startswith(BLOCKED) \
            else f"run `epc task start {task}`"
        out += checkout_lines(ws, repo, titled, task, review.last_heads(rounds).get(issue.repo.lower()),
                              lambda: missing)
    held = task_sections(lines).get(task)
    out += ["", *body.trimmed(lines[held[0]:held[1]])] if held else ["", "section: none"]
    out += ["", f"task review: {items.plural(len(rounds), 'round')} recorded", *review.round_lines(rounds, text)]
    return out + review.decisions(session, issue) + review.epic_decisions(session, issue)


def patch_view(ws, repo, task, branch):
    """The lines of the context of task, a patch's: its worktree, branch and range, its PR, and the
    Decisions of the epic the PR names."""
    from . import review
    branch = branch or worktree.task_feature(ws, repo, task, f"epc task view {task} <branch>")
    if task != tracking.patch_task(repo):
        tracking.check_patch(ws, repo, branch, task)
    out = [f"{task} of {branch}"]
    host, own = tracking.served(ws, repo)
    pull = session = None
    if host is not None:
        session = provider.session_of(host)
        issue = tracking.Issues(session, [own]).feature(branch, own)
        if issue is not None:
            raise Failure(f"{branch} has the feature issue {issue.reference}, which holds its tasks; run "
                          f"`epc task view {repo}#{issue.number}.<k>`")
        primary = layout.path(ws, repo)
        head = git("rev-parse", f"refs/heads/{branch}", cwd=primary) \
            if has_ref(primary, f"refs/heads/{branch}") else None
        pulls = [pull for pull in session.head_pulls(own, branch) if membership.feature_named(pull) is None]
        pull = membership.patch_pull(session, pulls, head)
    out.append(f"pr: {pull.reference}" if pull else "pr: none")

    def missing():
        if session is not None and tracking.patch_landed(tracking.Issues(session, [own]), ws, repo, branch):
            return f"{task} landed; {tracking.patch_fix(ws, repo, branch, landed=True, held=False)}"
        return f"run `{shlex.join(['epc', 'task', 'start', task, branch])}`"
    out += checkout_lines(ws, repo, branch, task, None, missing)
    return out + (review.epic_decisions(session, pull) if pull else [])


def checkout_lines(ws, repo, feature, task, reviewed, missing):
    """The lines naming task's worktree on feature, its task branch and its range to its head, from reviewed where
    the branch holds it, else from where it forked; missing() gives the fix of a missing worktree."""
    from . import review
    primary, named = layout.path(ws, repo), task_branch(feature, task)
    place = layout.path(ws, repo, feature, task)
    out = [f"worktree: {place}" if (place / ".git").exists() else f"worktree: none; {missing()}"]
    if not has_ref(primary, f"refs/heads/{named}"):
        return out
    head = git("rev-parse", f"refs/heads/{named}", cwd=primary)
    since = review.reached(primary, reviewed, head) or worktree.task_start(primary, feature, named)
    return out + [f"branch: {named}", f"range: {review.short(since)}..{review.short(head)}"]
