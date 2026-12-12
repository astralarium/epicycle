"""epc task add, edit, block and unblock: a task's line under `## Tasks` of its feature issue and
its section `## <repo>#<n>.<k> <title>`, the line's forms as lib/epicycle/tracking.py reads them.

Add lists `- [ ] <repo>#<n>.<k> <title>: Planned`, k after the largest of the issue's tasks of the
repo, struck ones included: below the line of --after, else the last task line; with --file, the
task's section holding the file's text goes after the section of --after, else the last task
section, else at the body's end. Edit rewrites the title in a task's line and heading, and its
section's text, keeping its status; block sets the status `Blocked by #<m>`; unblock sets
`In progress (`<task branch>`)` where the repo's primary checkout holds the task branch, else
Planned. A checked task, a cancelled one and a patch's task, which has no line, are refused.

Usage: epc task add (<item> | <branch>) [--after <task>] --title <title> [--file <section>]
       epc task edit <task> [--title <title>] [--file <section>]
       epc task block <task> <item>
       epc task unblock <task>

Environment: those of epicycle.provider.
"""

import re
import sys
from pathlib import Path

from . import body, config, launcher, layout, provider, tracking
from .branches import has_ref, task_branch
from .workspace import Failure
from .worktree import chosen_repos, item_of, item_repo, task_repo_named

# A task section's heading: its task, its title.
HEADING = re.compile(r"##\s+([^\s:]+#\d+\.\d+)(?:\s+(.*?))?\s*")
BLOCKED = "Blocked by "
PATCH_FIX = "epc plan add <epic> --pr <pr>"


def workspace_of(cwd):
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(launcher.CONVERT)
    return config.load_workspace(root)


def title_of(title):
    """title, stripped; refuses an empty one and one of several lines."""
    held = (title or "").strip()
    if not held or "\n" in held:
        raise Failure(f"--title takes the task's title, one line: {title!r}")
    return held


def section_text(path):
    """The lines of the section file at path, blank lines at either end dropped; refuses an
    unreadable or empty file and one holding a # or ## heading outside a fenced block."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Failure(f"--file {path} went unread: {getattr(error, 'strerror', None) or error}; "
                      "pass a readable text file") from None
    lines = body.trimmed(text.replace("\r\n", "\n").split("\n"))
    if not lines:
        raise Failure(f"--file {path} is empty; write the task's section into it")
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
        raise ValueError(f"{reference} lists no task {task}; its tasks: {listed(entries)}; add it: "
                         f"epc task add {item} --title <title>")
    index, title, rank, status = entries[task]
    return index, title, rank, tracking.status_of(rank, status)


def open_entry(text, reference, task, item, verb):
    """entry of task, refusing a checked task, naming its commit, and a cancelled one."""
    found = entry(text, reference, task, item)
    if found[2] == tracking.DONE:
        landed = "" if found[3] == "checked" else f", landed as {found[3]}"
        raise ValueError(f"{task} is checked{landed}; a landed task stays: for more work, "
                         f"epc task add {item} --title <title>")
    if found[2] == tracking.CANCELLED:
        raise ValueError(f"{task} is {found[3]}; nothing to {verb}: for its work, epc task add {item} --title <title>")
    return found


def added(text, reference, repo, number, title, section, after):
    """(text with the Planned line of the new task and its section, the task). Refuses a title an
    open task's line holds, naming that task: a rerun after a lost answer names the task added."""
    entries = tracking.task_entries(body.lines_of(text)[0])
    prefix = f"{repo}#{number}."
    held = [task for task, (_, held_title, rank, _) in entries.items()
            if task.startswith(prefix) and held_title == title and rank in (tracking.PLANNED, tracking.STARTED)]
    if held:
        raise ValueError(f"{reference} lists the open task {held[0]} {title}; re-plan it: "
                         f"epc task edit {held[0]} --file <section>, or pass another title")
    task = f"{repo}#{number}.{tracking.next_number(text, repo, number)}"
    if after is None:
        newline = body.lines_of(text)[1]
        put = tracking.put(text, task, tracking.PLANNED, "Planned", title)
        text = put + newline if text.endswith(newline) and not put.endswith(newline) else put
    else:
        if after not in entries:
            raise ValueError(f"{reference} lists no task {after}; its tasks: {listed(entries)}; pass one of them")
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


class Edit:
    """The body edit edit(text, *args), its ValueError a refusal; result: what its last call
    returned past the text."""

    def __init__(self, edit, *args):
        self.edit, self.args, self.result = edit, args, None

    def __call__(self, text):
        try:
            out = self.edit(text, *self.args)
        except ValueError as error:
            raise Failure(str(error)) from None
        if isinstance(out, tuple):
            out, self.result = out
        return out


def write(session, issue, edit):
    """Writes edit into issue's body; whether it wrote."""
    try:
        return session.edit_body(issue.repo, issue.number, edit)
    except provider.HostError as error:
        raise Failure(f"{issue.reference}: its task lines went unwritten: {error}; rerun") from None


def patch_refusal(task):
    return f"{task} is a patch's task, which has no line; give the patch a feature issue: {PATCH_FIX}"


def task_issue(ws, task):
    """(repo, issue number, session, the feature issue, its branch) of the task id task; refuses a
    patch's task."""
    repo = task_repo_named(ws, task)
    number = layout.task_issue(task)
    if number == 0:
        raise Failure(patch_refusal(task))
    return (repo, number, *tracking.feature_issue(ws, repo, number, command=None))


def feature_repo(ws, text, named, cwd):
    """The repo of the feature text names: an <owner>/<repo>#<n>'s, else the repo holding cwd,
    else ws's one repo."""
    if named is not None and named[1] is not None:
        return item_repo(ws, text, named, [], cwd)
    here = layout.place(ws, cwd).repo
    if here is None and len(ws.repos) != 1:
        raise Failure(f"{text} names a feature of the repo holding the current directory; run epc task add in a "
                      f"checkout of its repo, of {', '.join(ws.repos) or 'none'}")
    return chosen_repos(ws, [here or next(iter(ws.repos))], cwd)[0]


def add(feature, title, path=None, after=None, cwd=None, out=sys.stdout):
    """Lists a new Planned task on the feature issue feature names, an item or its branch, with
    its section of the file at path; prints the task. The exit status."""
    cwd = Path(cwd or Path.cwd())
    ws = workspace_of(cwd)
    title = title_of(title)
    section = section_text(path) if path is not None else None
    named = item_of(feature)
    repo = feature_repo(ws, feature, named, cwd)
    if named is not None:
        session, issue, _ = tracking.feature_issue(ws, repo, named[2], named[1] is None, "task add")
    else:
        host, own = tracking.served(ws, repo)
        if host is None:
            raise Failure(f"the origin of {repo} is on a host epc has no provider for; {tracking.NO_PROVIDER}")
        try:
            session = provider.session_of(host)
            issue = tracking.Issues(session, [own]).feature(feature, own)
        except provider.HostError as error:
            raise Failure(f"the feature issue of {feature} went unread: {error}; rerun once the host answers") from None
        if issue is None:
            raise Failure(f"{feature} has no feature issue in {own}: a patch's one task is "
                          f"{tracking.patch_task(repo)}; give the patch a feature issue: {PATCH_FIX}")
    edit = Edit(added, issue.reference, repo, issue.number, title, section, after)
    write(session, issue, edit)
    print(edit.result, file=out)
    return 0


def edit(task, title=None, path=None, cwd=None, out=sys.stdout):
    """Rewrites the title and section of task, keeping its status. The exit status."""
    if title is None and path is None:
        raise Failure("pass --title <title>, --file <section> or both")
    title = title_of(title) if title is not None else None
    section = section_text(path) if path is not None else None
    ws = workspace_of(Path(cwd or Path.cwd()))
    _, _, session, issue, _ = task_issue(ws, task)
    item = tracking.fix_item(ws, issue)
    wrote = write(session, issue, Edit(edited, issue.reference, task, item, title, section))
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
            raise Failure(f"{item} is {issue.reference}, the feature issue of {task}; name the issue that blocks it")
        return f"#{number}"
    return f"{own}#{number}"


def block(task, item, cwd=None, out=sys.stdout):
    """Sets the status of task's line `Blocked by <item>`. The exit status."""
    ws = workspace_of(Path(cwd or Path.cwd()))
    _, _, session, issue, _ = task_issue(ws, task)
    status = BLOCKED + blocker(item, task, issue)
    item = tracking.fix_item(ws, issue)
    wrote = write(session, issue, Edit(with_status, issue.reference, task, item, status, "block"))
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def unblock(task, cwd=None, out=sys.stdout):
    """Sets the status of task's blocked line In progress where the workspace holds its task
    branch, else Planned. The exit status."""
    ws = workspace_of(Path(cwd or Path.cwd()))
    repo, _, session, issue, branch = task_issue(ws, task)
    item = tracking.fix_item(ws, issue)
    held = has_ref(layout.path(ws, repo), f"refs/heads/{task_branch(branch, task)}")
    status = tracking.started(branch, task) if held else "Planned"

    def unblocked(text):
        found = open_entry(text, issue.reference, task, item, "unblock")
        if not found[3].startswith(BLOCKED):
            raise ValueError(f"{task} reads {found[3]}, no Blocked by; nothing to unblock")
        return with_status(text, issue.reference, task, item, status, "unblock")

    write(session, issue, Edit(unblocked))
    print(f"{issue.reference} task {task}: {status}", file=out)
    return 0
