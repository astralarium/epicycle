"""`epc task` commands: a task's line and section in its feature issue, and its worktree."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from typing import NamedTuple
from typing import TextIO

from . import agent
from . import body
from . import config
from . import environment
from . import epic
from . import fields
from . import history
from . import items
from . import layout
from . import membership
from . import provider
from . import style
from . import tracking
from . import worktree
from .feature import check_at_work
from .feature import finish_squashed
from .feature import finishing
from .feature import squash_task
from .git import Failure
from .git import default_base
from .git import git
from .git import has_origin
from .git import has_ref
from .git import is_ancestor
from .git import task_branch
from .items import Edit
from .worktree import chosen_repos
from .worktree import current_repo
from .worktree import item_of
from .worktree import item_repo
from .worktree import task_issue
from .worktree import task_named

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from . import review


TASK_TRAILER = re.compile(r"Task:(.*)", re.IGNORECASE)
# The name a section file's heading gives a task that has no number so far.
NEW_TASK = rf"(?:{layout.OWNER_REPO})?#N\.[0-9]+"


def title_of(title: str) -> str:
    return items.one_line(title, "--title", "the task's title")


def section_text(path: str | Path, own: str, title: str | None = None) -> list[str]:
    """The file's lines, without a first line that is the task's own `##` heading.
    own: a pattern of the task's name as that heading opens; title: of a new task,
    which the heading may repeat instead.
    Refuses an unreadable or empty file, and, outside a fenced block, a section opening
    or a Waits for entry that is no task id."""
    text = items.file_text(path, "the task's section")
    lines = body.trimmed(text.replace("\r\n", "\n").split("\n"))
    headed = re.fullmatch(r"##\s+((\S+).*?)\s*", lines[0])
    # A heading alone stays, to be refused: it would leave the section empty.
    if (
        len(lines) > 1
        and headed
        and (headed[1] == title or re.fullmatch(own, headed[2].strip("`")))
    ):
        lines = body.trimmed(lines[1:])
    for index in body.unfenced(lines):
        if body.HEADING.match(lines[index]):
            raise Failure(
                f"--file {path} has the section opening {lines[index].strip()!r}; "
                "epc writes the task's opening; write a ## heading as ###, or drop a <details> line"
            )
    for entry in waits_of(lines):
        if not fields.WAIT.fullmatch(entry):
            raise Failure(
                f"--file {path} has the Waits for entry {entry!r}; name each task {fields.NAME_FORM} "
                "or issue #<n>, with <owner>/<repo> before the # for another repo, "
                "and drop the line for a task that waits for nothing"
            )
    return lines


def task_sections(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Returns name -> (index of its section's opening, index where the next section opens)."""
    starts = [index for index in body.unfenced(lines) if body.HEADING.match(lines[index])]
    out = {}
    for at, start in enumerate(starts):
        name = fields.heading_task(lines[start])
        if name and name not in out:
            out[name] = start, starts[at + 1] if at + 1 < len(starts) else len(lines)
    return out


def with_block(lines: list[str], at: int, block: list[str]) -> list[str]:
    head, tail = body.trimmed(lines[:at]), body.trimmed(lines[at:])
    return head + ([""] if head else []) + block + ([""] + tail if tail else [])


def put_section(
    lines: list[str],
    task: layout.Task,
    title: str,
    text: list[str],
    after: layout.Task | None = None,
) -> list[str]:
    """lines with task's section, titled title, written whole, collapsed and closed.
    Raises ValueError as body.check_closed does."""
    body.check_closed(text, f"the section of {task}")
    sections = task_sections(lines)
    block = fields.collapsed(fields.section_name(task.name, title), text)
    if task.name in sections:
        tail = lines[body.block_ends(lines, sections[task.name])[1] :]
        gap = [""] if tail and tail[0].strip() else []
        return lines[: sections[task.name][0]] + block + gap + tail
    if after is not None and after.name in sections:
        at = sections[after.name][1]
    elif sections:
        at = max(end for _, end in sections.values())
    else:
        at = len(lines)
    return with_block(lines, at, block)


def dropped_section(lines: list[str], task: layout.Task) -> list[str]:
    span = task_sections(lines).get(task.name)
    if span is None:
        return lines
    stop = body.block_ends(lines, span)[1]
    while stop < len(lines) and not lines[stop].strip():
        stop += 1
    kept = lines[: span[0]] + lines[stop:]
    return kept if stop < len(lines) else body.trimmed(kept)


class Body:
    """A body's lines, keeping the newline and the final line end."""

    def __init__(self, text: str) -> None:
        self.lines, self.newline = body.lines_of(text)
        self.ending = len(self.lines) > 1 and self.lines[-1] == ""
        if self.ending:
            self.lines.pop()

    def text(self) -> str:
        return self.newline.join(self.lines + ([""] if self.ending else []))


def listed(entries: Iterable[str]) -> str:
    return ", ".join(entries) or "none"


def check_fences(text: str, reference: str) -> None:
    """Refuses a body in which a fence left open hides text from the task lines."""
    if hidden := tracking.open_fence(body.lines_of(text)[0]):
        raise Failure(
            f"{reference}: cannot read {hidden}; close it with `epc issue edit {reference}`"
        )


def entry(text: str, reference: str, task: layout.Task, item: str) -> tuple[int, fields.TaskLine]:
    """Returns (index, the line) of task in text.
    Refuses a task without a line.
    item: the feature issue as a fix names it."""
    check_fences(text, reference)
    lines = body.lines_of(text)[0]
    entries = tracking.task_lines(lines, task.repo)
    if task not in entries:
        if fix := tracking.unread_fix(lines, task):
            raise ValueError(f"{reference} lists no task {task}: {fix}")
        raise ValueError(
            f"{reference} lists no task {task}; its tasks: {listed(entries)}; run "
            f"`epc task add {item} --title <title>`"
        )
    return entries[task]


def open_entry(
    text: str, reference: str, task: layout.Task, item: str
) -> tuple[int, fields.TaskLine]:
    """Refuses a finished task, naming its commit, and a cancelled task."""
    index, line = entry(text, reference, task, item)
    if line.rank == fields.DONE:
        raise ValueError(
            f"{task} is finished as {line.status}; for more work, "
            f"run `epc task add {item} --title <title>`"
        )
    if line.rank == fields.CANCELLED:
        raise ValueError(
            f"{task} is {line.status}; to do its work, run `epc task add {item} --title <title>`"
        )
    return index, line


def added(
    text: str,
    reference: str,
    repo: str,
    number: int,
    title: str,
    section: list[str] | None,
    after: layout.Task | None,
) -> tuple[str, layout.Task]:
    """Returns (text with the new task's line and section, the task).
    Refuses a title an open task's line holds, naming that task:
    after a lost answer, a rerun names the task added."""
    check_fences(text, reference)
    entries = tracking.task_lines(body.lines_of(text)[0], repo)
    held = [
        task
        for task, (_, line) in entries.items()
        if task.number == number
        and line.title == title
        and line.rank in (fields.PLANNED, fields.STARTED)
    ]
    if held:
        raise ValueError(
            f"{reference} lists the open task {held[0]} {title}; run "
            f"`epc task edit {held[0]} --file <section>`, or pass another title"
        )
    task = layout.Task(repo, f"#{number}.{tracking.next_number(text, repo, number)}")
    if after is None:
        newline = body.lines_of(text)[1]
        put = tracking.put(text, task, fields.PLANNED_STATUS, title)
        text = put + newline if text.endswith(newline) and not put.endswith(newline) else put
    else:
        if after not in entries:
            raise ValueError(
                f"{reference} lists no task {after}; its tasks: {listed(entries)}; pass one of its tasks"
            )
        held = Body(text)
        lines, below = held.lines, entries[after][0] + 1
        while below < len(lines) and lines[below].strip() and lines[below][:1].isspace():
            below += 1
        lines[below:below] = [fields.TaskLine(task.name, title, fields.PLANNED_STATUS).text()]
        text = held.text()
    if section is not None:
        held = Body(text)
        held.lines = put_section(held.lines, task, title, section, after)
        text = held.text()
    return text, task


def edited(
    text: str,
    reference: str,
    task: layout.Task,
    item: str,
    title: str | None,
    section: list[str] | None,
) -> str:
    index, line = open_entry(text, reference, task, item)
    held = Body(text)
    if title is not None:
        span = task_sections(held.lines).get(task.name)
        if span and section is None:
            past_text = body.block_ends(held.lines, span)[0]
            section = body.trimmed(held.lines[span[0] + 1 : past_text])
        held.lines[index] = fields.TaskLine(task.name, title, line.status).text()
    if section is not None:
        held.lines = put_section(held.lines, task, line.title if title is None else title, section)
    return held.text()


def with_status(text: str, reference: str, task: layout.Task, item: str, status: str) -> str:
    index, line = open_entry(text, reference, task, item)
    held = Body(text)
    held.lines[index] = fields.TaskLine(task.name, line.title, status).text()
    return held.text()


def write(
    session: provider.Session, issue: provider.Details, edit: Callable[[str], str], rerun: str
) -> bool:
    """Returns whether the body changed.
    rerun: the command to run again once the host answers."""
    try:
        return session.edit_body(issue.repo, issue.number, edit)
    except provider.HostError as error:
        raise Failure(
            f"{issue.reference}: cannot write its task lines: {error}; run `{rerun}` again"
        ) from None


def feature_repo(
    ws: layout.Workspace,
    text: str,
    named: tuple[provider.GitHub | None, str | None, int] | None,
    cwd: Path,
    again: str,
) -> str:
    if named is not None and named[1] is not None:
        return item_repo(ws, text, named, [], cwd)
    here = current_repo(ws, cwd)
    if here is None:
        raise Failure(
            f"{text} does not name a repo, and the current folder is not in one; run `{again}` "
            f"in a checkout of its repo: {', '.join(ws.repos) or 'none'}"
        )
    return chosen_repos(ws, [here], cwd)[0]


def add_command(feature: str, title: str, path: str | Path | None, after: str | None) -> str:
    flags = [
        *(["--title", title] if title else []),
        *(["--file", str(path)] if path else []),
        *(["--after", str(after)] if after else []),
    ]
    return tracking.quoted(["epc", "task", "add", feature, *flags])


def add(
    feature: str,
    title: str,
    path: str | Path | None = None,
    after: str | None = None,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Prints the task."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    after = None if after is None else task_named(ws, after, cwd)
    title = title_of(title)
    section = section_text(path, NEW_TASK, title) if path is not None else None
    named = item_of(feature)
    again = add_command(feature, title, path, after)
    # The one fix run from another folder, where a relative --file path does not resolve.
    elsewhere = add_command(feature, title, None if path is None else cwd / path, after)
    repo = feature_repo(ws, feature, named, cwd, elsewhere)
    if named is not None:
        session, issue, branch = tracking.feature_issue(
            ws,
            repo,
            named[2],
            named[1] is None,
            "task add",
            rerun=again,
            naming=partial(add_command, title=title, path=path, after=after),
        )
    else:
        host, own = tracking.served(ws, repo)
        if host is None:
            raise Failure(f"the origin of {repo} is not on GitHub")
        try:
            session = provider.session_of(host, ws.root)
            issues = tracking.Issues(session, [own])
            issue = issues.feature(feature, own)
            fix = tracking.issue_fix(issues, own, feature) if issue is None else None
        except provider.HostError as error:
            raise Failure(
                f"cannot read the feature issue of {feature}: {error}; run `{again}` again"
            ) from None
        if issue is None:
            raise Failure(f"{feature} has no open feature issue in {own}; run `{fix}`")
        branch = feature
    worktree.check_going_on(ws, repo, (session, issue, branch), "a task", again)
    if section is not None:
        check_endless(f"--file {path}", waits_of(section), issue.repo, issue.parent, issue.key)
    edit = Edit(None, added, issue.reference, repo, issue.number, title, section, after)
    write(session, issue, edit, again)
    print(edit.result[0], file=out)
    return 0


def edit(
    task: str,
    title: str | None = None,
    path: str | Path | None = None,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    if title is None and path is None:
        raise Failure("pass --title <title>, --file <section> or both")
    title = title_of(title) if title is not None else None
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    section = None
    if path is not None:
        own = re.escape(tracking.served(ws, task.repo)[1])
        section = section_text(path, rf"(?i:{own})?{re.escape(task.name)}")
    again = "epc task edit " + shlex.join(
        [
            task,
            *(["--title", title] if title is not None else []),
            *(["--file", str(path)] if path is not None else []),
        ]
    )
    session, issue, _ = task_issue(ws, task, again)
    item = tracking.fix_item(ws, issue)
    if section is not None:
        check_endless(f"--file {path}", waits_of(section), issue.repo, issue.parent, issue.key)
    wrote = write(
        session, issue, Edit(None, edited, issue.reference, task, item, title, section), again
    )
    print(f"{issue.reference} task {task}: {'edited' if wrote else 'already as given'}", file=out)
    return 0


def blocker(item: str, task: str, issue: provider.Details) -> str:
    """Refuses the feature issue of task as its blocker."""
    named = item_of(item)
    if named is None:
        raise Failure(
            f"{item!r} does not name an issue or PR; give <n>, <owner>/<repo>#<n> or its URL"
        )
    _, own, number = named
    if own is None or own.lower() == issue.repo.lower():
        if number == issue.number:
            raise Failure(
                f"{item} is {issue.reference}, the feature issue of {task}; name the issue that blocks {task}"
            )
        return f"#{number}"
    return f"{own}#{number}"


def block(task: str, item: str, cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    again = shlex.join(["epc", "task", "block", task, item])
    session, issue, _ = task_issue(ws, task, again)
    status = fields.blocked_status(blocker(item, task, issue))
    item = tracking.fix_item(ws, issue)
    wrote = write(
        session, issue, Edit(None, with_status, issue.reference, task, item, status), again
    )
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def unblock(task: str, cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    session, issue, branch = task_issue(ws, task, f"epc task unblock {task}")
    item = tracking.fix_item(ws, issue)
    held = has_ref(layout.path(ws, task.repo), f"refs/heads/{task_branch(branch, task)}")
    status = fields.STARTED_STATUS if held else fields.PLANNED_STATUS

    def unblocked(text: str) -> str:
        _, line = open_entry(text, issue.reference, task, item)
        if not line.blocked:
            raise ValueError(f"{task} is {line.status}, not blocked")
        return with_status(text, issue.reference, task, item, status)

    write(session, issue, Edit(None, unblocked), f"epc task unblock {task}")
    print(f"{issue.reference} task {task}: {status}", file=out)
    return 0


def unread_note(error: tracking.Unread, task: str, then: str, command: str, also: str = "") -> None:
    """Says that the check of task against its issue did not happen.
    Says nothing for a repo without a provider, which has nothing to read.
    then: what continues unchecked.
    command: the `epc` command that redoes the check.
    also: what else stays unchecked."""
    if error.host:
        style.say_rerun(
            f"epc: cannot read {error.reference}: {error.reason}; {then} unchecked{also}; "
            f"run `{command}` again"
        )


def titled_refusal(issue: provider.Details, task: str, titled: str, branch: str | None) -> None:
    if branch is not None and branch != titled:
        raise Failure(
            f"{issue.reference}, the issue of {task}, names the branch {titled} in its title; "
            f"pass {titled} or no branch"
        )


def finished_refusal(task: str, commit: str) -> str:
    return f"{task} is finished as {commit}; to undo it, run `git revert {commit}` in a new task"


def check_going(ws: layout.Workspace, issue: provider.Details, task: layout.Task) -> None:
    """Refuses a finish where the line of task in issue is cancelled or blocked."""
    check_fences(issue.body, issue.reference)
    held = tracking.task_lines(body.lines_of(issue.body)[0], task.repo).get(task)
    if held is None:
        return
    if held[1].rank == fields.CANCELLED:
        raise Failure(
            f"{task} is {held[1].status}; to do its work, run "
            f"`epc task add {tracking.fix_item(ws, issue)} --title <title>`"
        )
    blocked(task, held[1].status)


def blocked(task: str, status: str) -> None:
    if status.startswith(fields.BLOCKED):
        raise Failure(f"{task} is {status}; once it clears, run `epc task unblock {task}`")


def start_issue(
    ws: layout.Workspace, repo: str, task: layout.Task, branch: str | None, rerun: str
) -> tuple[provider.Session, provider.Details, str] | None:
    """Returns (session, feature issue, branch) of task;
    a given branch is checked against the issue's title.
    Returns None where the issue goes unread and branch is given (unread_note).
    Refuses an unread issue without branch.
    rerun: the caller's command."""
    try:
        session, issue, titled = task_issue(ws, task)
    except tracking.Unread as error:
        if branch is None:
            again = f"run `{rerun}` again, or " if error.host else ""
            named = rerun.replace(f"start {task}", f"start {task} <feature branch>")
            raise Failure(
                f"cannot read {error.reference}: {error.reason}; {again}run `{named}`"
            ) from None
        unread_note(error, task, f"{task} goes on {branch}", rerun, ", its Waits for included")
        return None
    titled_refusal(issue, task, titled, branch)
    return session, issue, titled


class WaitedIssue(str):
    """The whole issue a wait names, as commands print it, <repo>#<n>."""

    def __init__(self, text: str) -> None:
        self.repo = text.split("#")[0]


class Whole(NamedTuple):
    """The state of a wait for a whole issue, read where a task's wait reads its line."""

    rank: int
    status: str


Found = tuple[provider.Session, provider.Details]
Wait = tuple[layout.Task | WaitedIssue, Found, fields.TaskLine | Whole]


class WaitError(Exception):
    """A Waits for entry that is not over and never will be, or whose issue went unread (unread).
    task: the task or issue the entry names; None for an entry naming none.
    fix: the fix where re-planning the task is none."""

    def __init__(
        self,
        why: str,
        unread: bool = False,
        task: layout.Task | WaitedIssue | None = None,
        fix: str | None = None,
        error: provider.HostError | None = None,
    ) -> None:
        super().__init__(why)
        self.why, self.unread, self.task, self.fix = why, unread, task, fix
        self.error = error
        self.reason = ""  # what the task waits for and why, as judge_waits says it


def unfenced_within(lines: list[str], start: int, end: int) -> list[str]:
    """Returns lines[start:end], each line of a fenced block blank."""
    outside = set(body.unfenced(lines))
    return [lines[index] if index in outside else "" for index in range(start, end)]


def waits_of(section: list[str]) -> list[str]:
    return fields.waits_for(unfenced_within(section, 0, len(section)))


def waits_for(lines: list[str], task: layout.Task) -> list[str]:
    held = task_sections(lines).get(task.name)
    return fields.waits_for(unfenced_within(lines, held[0] + 1, held[1])) if held else []


def wait_items(lines: list[str], task: layout.Task, own: str) -> list[tuple[tuple[str, int], str]]:
    """((owner/repo, number), task name) of each item task names in its Waits for,
    the name empty for a whole issue. own: the owner/repo of the issue lines are of."""
    found = (fields.WAIT.fullmatch(named) for named in waits_for(lines, task))
    return [
        (
            (entry["own"] or own, int(entry["number"])),
            f"#{entry['number']}{entry['k']}" if entry["k"] else "",
        )
        for entry in found
        if entry
    ]


def endless(
    ref: tuple[str, int], parent: tuple[str, int] | None, feature: tuple[str, int] | None
) -> str | None:
    """Why a task can never stop waiting for the whole issue ref; None where it can.
    parent, feature: (owner/repo, number) of the task's epic and feature; None for one it lacks."""
    for own, name in (
        (feature, "the task's own feature"),
        (parent, "the epic of the task's feature"),
    ):
        if own and membership.key(own) == membership.key(ref):
            return name
    return None


def check_endless(
    where: str,
    entries: list[str],
    repo: str,
    parent: tuple[str, int] | None,
    feature: tuple[str, int] | None = None,
) -> None:
    """Refuses a Waits for entry that is endless.
    where: what has the entries. repo: the owner/repo of an entry that names none."""
    for named in entries:
        entry = fields.WAIT.fullmatch(named)
        if entry is None or entry["k"]:
            continue
        if why := endless((entry["own"] or repo, int(entry["number"])), parent, feature):
            raise Failure(f"{where} has the Waits for entry {named!r}, {why}; drop the entry")


def waited_issue(
    ws: layout.Workspace,
    repo: str,
    number: int,
    waited: layout.Task | WaitedIssue,
    read: dict[tuple[str, int], Found],
) -> Found:
    """The issue that the wait for waited reads, of ws's repo. Raises WaitError,
    also for an author outside the core trust level, whose issue ends no wait,
    and for a feature whose title names no branch, whose PR epc cannot find.
    read: as for read_wait."""
    host, own = tracking.served(ws, repo)
    try:
        if (repo, number) not in read:
            assert host is not None  # task's own repo, or one origin_repo found by its owner/repo
            # A session of read keeps the permissions it has read.
            held = (session for session, _ in read.values() if session.host is host)
            session = next(held, None) or provider.session_of(host, ws.root)
            read[repo, number] = session, session.details(own, number)
        session, issue = read[repo, number]
        trusted = session.trusted(issue.repo, issue.author)
    except provider.HostError as error:
        if error.status in epic.GONE:
            why = str(error) if error.status == provider.TRANSFERRED else None
            raise WaitError(why or f"{own} has no issue {number}", task=waited) from None
        raise WaitError(
            f"cannot read {own}#{number}: {error}", unread=True, task=waited, error=error
        ) from None
    if not trusted:
        raise WaitError(
            f"{issue.reference} {issue.kind} {issue.state} {issue.author}: opened by an author "
            "outside the core trust level",
            task=waited,
        )
    if issue.kind != "issue":
        raise WaitError(f"{issue.reference} is a PR, not an issue", task=waited)
    entries = tracking.task_lines(body.lines_of(issue.body)[0], repo)
    if entries and epic.feature_head(session, issue) is None:
        raise WaitError(
            f"the title of {issue.reference} does not name a branch",
            task=waited,
            fix=f"run `{tracking.retitle_command(issue)}`",
        )
    return session, issue


def read_wait(
    ws: layout.Workspace,
    task: layout.Task,
    named: str,
    read: dict[tuple[str, int], Found],
) -> Wait:
    """Returns (waited task or issue, its waited_issue, state) of named,
    a Waits for entry of task. The state of a task is its line.
    Raises WaitError, also for a wait that is cancelled: a task that is,
    a task of a cancelled feature, whatever its line holds,
    an unfinished task of a feature that closed, and an issue not closed as completed.
    read: (repo, issue number) -> waited_issue answer, filled as it reads;
    it holds the issue of task."""
    entry = fields.WAIT.fullmatch(named)
    if entry is None:
        raise WaitError(
            f"not a task id of the form {fields.NAME_FORM} or {fields.OWNED_FORM}, or #<n>"
        )
    repo = task.repo if entry["own"] is None else worktree.origin_repo(ws, entry["own"])
    if repo is None:
        raise WaitError(worktree.NO_ORIGIN.format(own=entry["own"]), fix=worktree.ADD_REPO)
    number = int(entry["number"])
    if entry["k"] is None:
        waited = WaitedIssue(f"{repo}#{number}")
        feature = read[task.repo, task.number][1]
        if why := endless((entry["own"] or feature.repo, number), feature.parent, feature.key):
            raise WaitError(why, task=waited)
        found = waited_issue(ws, repo, number, waited, read)
        issue = found[1]
        if issue.dropped:
            raise WaitError(f"{issue.reference} was closed, but not as completed", task=waited)
        if issue.state == "open":
            return waited, found, Whole(fields.PLANNED, "open")
        return waited, found, Whole(fields.DONE, "closed")
    waited = layout.Task(repo, f"#{number}{entry['k']}")
    if waited == task:
        raise WaitError("the task itself", task=waited)
    found = waited_issue(ws, repo, number, waited, read)
    issue = found[1]
    entries = tracking.task_lines(body.lines_of(issue.body)[0], repo)
    if waited not in entries:
        fix = tracking.unread_fix(body.lines_of(issue.body)[0], waited)
        raise WaitError(f"{issue.reference} has no line for {waited}", task=waited, fix=fix)
    line = entries[waited][1]
    if issue.dropped or issue.state != "open" and line.rank < fields.DONE:
        ended = "was cancelled" if issue.dropped else "closed with the task unfinished"
        why = fields.cancelled_status(f"its feature {issue.reference} {ended}")
        raise WaitError(why, task=waited)
    if line.rank == fields.CANCELLED:
        raise WaitError(line.status, task=waited)
    return waited, found, line


def wait_status(line: fields.TaskLine | Whole) -> str:
    if isinstance(line, fields.TaskLine) and line.rank == fields.DONE:
        return f"finished as {line.status}"
    return line.status


def waits_line(
    ws: layout.Workspace,
    task: layout.Task,
    found: tuple[provider.Session, provider.Details, str],
) -> str | None:
    """Returns None for a Waits for without tasks."""
    read = {(task.repo, found[1].number): found[:2]}
    shown = []
    for named in waits_for(body.lines_of(found[1].body)[0], task):
        try:
            waited, _, line = read_wait(ws, task, named, read)
            shown.append(f"{waited} ({wait_status(line)})")
        except WaitError as error:
            shown.append(f"{error.task or named or 'an empty entry'} ({error.why})")
    return f"waits for: {', '.join(shown)}" if shown else None


def judge_waits(
    ws: layout.Workspace,
    task: layout.Task,
    issue: provider.Details,
    read: dict[tuple[str, int], Found],
) -> tuple[list[Wait], list[tuple[layout.Task | WaitedIssue, fields.TaskLine | Whole]]]:
    """Judges whether the Waits for of task, in its feature issue, lets it start.
    Returns (each wait as read_wait gives it, (task, state) of each wait that is not finished).
    read: as for read_wait. Raises WaitError, with its reason and its fix."""
    waits = []
    for named in waits_for(body.lines_of(issue.body)[0], task):
        try:
            waits.append(read_wait(ws, task, named, read))
        except WaitError as error:
            error.reason = f"waits for {error.task or named or 'an empty entry'} ({error.why})"
            error.fix = error.fix or f"run `epc task edit {task} --file <section>`"
            raise
    return waits, [(waited, line) for waited, _, line in waits if line.rank != fields.DONE]


def hold_waits(
    ws: layout.Workspace,
    task: layout.Task,
    found: tuple[provider.Session, provider.Details, str],
    rerun: str,
) -> None:
    """Refuses a Planned task until each task and issue in its Waits for is finished:
    one that is not finished refuses, naming each with its status;
    one that can never finish refuses, naming the fix;
    an unread issue refuses, naming the rerun.
    A waited epic stands for its completed features.
    Where a wait of repo belongs to another feature, fetches origin as `epc feature merge` does.
    Where a branch of the feature's stack holds that commit and the feature branch lacks it,
    refuses, naming the merges, lower branches of the stack first.
    found: the feature_issue answer of task's issue."""
    session, issue, branch = found
    repo = task.repo
    try:
        waits, unmet = judge_waits(ws, task, issue, {(repo, issue.number): found[:2]})
    except WaitError as error:
        fix = f"run `{rerun}` again" if error.unread else error.fix
        raise Failure(f"{task} {error.reason}; {fix}") from None
    if unmet:
        shown = ", ".join(f"{waited} ({wait_status(line)})" for waited, line in unmet)
        once = "it finishes" if len(unmet) == 1 else "they finish"
        raise Failure(f"{task} waits for {shown}; run `{rerun}` again once {once}")
    primary = layout.path(ws, repo)
    feature = f"refs/heads/{branch}"
    if not has_ref(primary, feature):
        return
    # The merge of an upstream PR closes no issue of the fork.
    upstream = tracking.upstream_of(ws, repo) is not None
    others, work = False, []  # (waited, the name of a commit that holds its work)
    for waited, (held_session, held_issue), line in waits:
        try:
            subs = epic.subs_of(held_session, held_issue) if isinstance(line, Whole) else []
            for done in epic.completed(held_session, subs) if subs else [held_issue]:
                if done.repo.lower() != issue.repo.lower():
                    continue
                commit = None
                if done.key != issue.key:
                    others = True
                    if upstream or done.state != "open":
                        commit = merge_commit(held_session, done)
                if commit or isinstance(line, fields.TaskLine):
                    work.append((waited, commit or line.status))
                    continue
                # A feature without a merge commit: the commits of its tasks.
                entries = tracking.task_lines(body.lines_of(done.body)[0], repo).values()
                work += [(waited, one.status) for _, one in entries if one.rank == fields.DONE]
        except provider.HostError as error:
            raise Failure(
                f"cannot read the PRs of {waited}, which {task} waits for: {error}; "
                f"run `{rerun}` again"
            ) from None
    if others and has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        except Failure as error:
            raise Failure(f"{error}; run `{rerun}` again once origin is reachable") from None
        if upstream:
            try:
                history.fetch_upstream(primary)
            except Failure as error:
                raise Failure(f"{error}; run `{rerun}` again once upstream is reachable") from None
    lacking = []
    for waited, name in work:
        commit = commit_of(primary, name)
        if commit is not None and not is_ancestor(primary, commit, feature):
            lacking.append((waited, commit))
    if not lacking:
        return
    stack = stack_of(session, issue, ws, repo, rerun)
    held, lowest = [], -1
    for waited, commit in lacking:
        holders = [
            index for index, (_, ref) in enumerate(stack) if is_ancestor(primary, commit, ref)
        ]
        if holders:
            held.append(waited)
            lowest = max(lowest, holders[0])
    if not held:
        return
    chain = [branch, *(name for name, _ in stack[: lowest + 1])]
    named_repo = ["--repo", repo] if len(ws.repos) > 1 else []
    merges = [
        "`epc feature merge " + shlex.join([chain[at], chain[at + 1], *named_repo]) + "`"
        for at in reversed(range(lowest + 1))
    ]
    raise Failure(
        f"{branch} does not have the work of {', '.join(dict.fromkeys(held))}, which {task} waits for and "
        f"{stack[lowest][0]} has; run {', then '.join(merges)}"
    )


def merge_commit(session: provider.Session, issue: provider.Details) -> str | None:
    """Returns None until a PR merges."""
    pulls = tracking.feature_pulls(session, issue, needed=True)
    pulls = [pull for pull in pulls if pull.state == "merged"]
    return (pulls[-1].merge_commit_sha or None) if pulls else None


def commit_of(primary: Path, name: str) -> str | None:
    """Returns None for a name that is no commit, or a commit primary lacks."""
    if not re.fullmatch(r"[0-9a-f]{7,40}", name):
        return None
    run = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", f"{name}^{{commit}}"],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    return run.stdout.strip() if run.returncode == 0 else None


def stack_of(
    session: provider.Session, issue: provider.Details, ws: layout.Workspace, repo: str, rerun: str
) -> list[tuple[str, str]]:
    """Returns (branch, ref) of each branch in the stack of issue's feature in ws's repo:
    its Base, each Base below, then the repo's default branch, at upstream's ref with an upstream.
    A Base is skipped where its feature issue closed, it gives way (tracking.merged_base)
    or the repo lacks it."""
    issues, names, seen, current = tracking.Issues(session, [issue.repo]), [], set(), issue
    primary = layout.path(ws, repo)
    default = default_base(primary, repo)
    try:
        named = tracking.base_named(issues, issue)
        while named is not None and named[0] not in {*seen, default[0]}:
            branch, found = named
            seen.add(branch)
            onto = tracking.merged_base(issues, issue.repo, branch, primary)
            if onto is not None:
                named = onto, issues.feature(onto, issue.repo)
                continue
            if found is None or found.state == "open":
                names.append(branch)
            current = found or current
            named = tracking.base_named(issues, found) if found is not None else None
    except provider.HostError as error:
        raise Failure(
            f"cannot read the Base of {current.reference}: {error}; run `{rerun}` again"
        ) from None
    out = []
    for name in names:
        try:
            out.append((name, worktree.base_of(primary, repo, name)[1]))
        except Failure:
            continue
    return [*out, (default[0], history.listed_base(ws, repo, *default)[1])]


def check_owner(
    session: provider.Session,
    issue: provider.Details,
    going: str | None = None,
    rerun: str | None = None,
) -> None:
    """Refuses, where agents have an identity,
    a feature whose issue's Owner line names another orchestrator.
    An unread agents' login warns with going, naming the caller's step that continues;
    otherwise refuses, naming rerun."""
    try:
        refusal = tracking.owned_body(session, issue)
    except provider.HostError as error:
        if going is None:
            fixable = isinstance(error, provider.Refused) or error.status == 401
            fix = "fix that, then " if fixable else ""
            raise Failure(
                f"cannot read the agents' login: {error}; {fix}run `{rerun}` again"
            ) from None
        print(
            f"epc: cannot read the agents' login: {error}; {going}, its Owner line unchecked",
            flush=True,
        )
        return
    if refusal:
        raise Failure(refusal)


def check_elsewhere(
    ws: layout.Workspace, task: layout.Task, branch: str, line: fields.TaskLine
) -> None:
    """Refuses a started task whose task branch the workspace lacks.
    Names --take."""
    held = task_branch(branch, task)
    if line.rank == fields.STARTED and not has_ref(
        layout.path(ws, task.repo), f"refs/heads/{held}"
    ):
        raise Failure(
            f"{task} is {line.status}, but this workspace does not have its task branch; leave the task, or run "
            f"`epc task start {task} --take` to start it again from the head of {branch}"
        )


def start(
    task: str, branch: str | None = None, cwd: str | Path | None = None, take: bool = False
) -> int:
    """Refuses a feature whose PR is ready or merged.
    Where agents have an identity, refuses a feature another orchestrator owns (check_owner),
    one that none owns
    and a task under way elsewhere (check_elsewhere); take starts from the branch's head."""
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    repo = task.repo
    rerun = f"epc task start {task}" + (f" {shlex.quote(branch)}" if branch else "")
    rerun += " --take" if take else ""
    found = start_issue(ws, repo, task, branch, rerun)
    if found is not None:
        session, issue, branch = found
        fix = tracking.fix_item(ws, issue)
        try:
            _, line = open_entry(issue.body, issue.reference, task, fix)
        except ValueError as error:
            raise Failure(str(error)) from None
        blocked(task, line.status)
        check_owner(session, issue, f"{task} goes on {branch}")
        if session.identified() and tracking.owner_of(issue.body) is None:
            raise Failure(
                f"{issue.reference} has no Owner line; "
                f"run `{shlex.join(['epc', 'feature', 'start', fix])}`"
            )
        if line.rank == fields.PLANNED:
            hold_waits(ws, task, found, rerun)
        if not take and session.identified():
            check_elsewhere(ws, task, branch, line)
    else:
        assert branch is not None  # start_issue refuses without one
        fix = shlex.join([branch] if len(ws.repos) == 1 else [branch, "--repo", repo])
    check_at_work(ws, repo, branch, task, [], rerun, f"{task} goes on {branch}")
    worktree.check_feature_folder(ws, repo, branch, fix)
    failed = worktree.add_task(ws, repo, branch, task, rerun)
    if found is not None and (layout.path(ws, repo, branch, task) / ".git").exists():
        try:
            tracking.start(session, issue, task)
        except tracking.Owned:
            tracking.owned_after(failed)
            raise
    if failed:
        raise Failure("; ".join(failed))
    return 0


def check_trailers(task: str, branch: str | None, message: str | None) -> None:
    """Refuses a message whose last paragraph holds a Task: trailer.
    Names the message without it."""
    if message is None:
        return
    lines = message.rstrip().splitlines()
    blank = max((index for index, line in enumerate(lines) if not line.strip()), default=0)
    held = [line for line in lines[blank + 1 :] if blank and TASK_TRAILER.fullmatch(line)]
    if not held:
        return
    kept = "\n".join(
        lines[: blank + 1] + [line for line in lines[blank + 1 :] if line not in held]
    ).rstrip()
    shown = kept if "\n" not in kept else tracking.Placeholder("<the message without it>")
    fix = tracking.finish_command(task, branch, shown)
    raise Failure(f"the message has the trailer `{held[0]}`; run `{fix}`")


def check_closing(checkout: Path, task: layout.Task, branch: str, message: str) -> None:
    """Refuses a message that closes an issue, in a repo with epicycle.json:
    a rebase and a merge commit bring it to the default branch, where the host acts on it."""
    from . import review

    if (checkout / layout.CONFIG).is_file() and (words := review.closing_words(message)):
        named = ", ".join(f'"{word}"' for word in words)
        fix = tracking.finish_command(task, branch, tracking.MESSAGE)
        raise Failure(
            f"the message has {named}, which closes an issue at the merge; reword it, then run `{fix}`"
        )


def finish(
    task: str,
    message: str | None = None,
    branch: str | None = None,
    cwd: str | Path | None = None,
) -> int:
    """A task whose trailer the branch or origin holds is not committed again
    (feature.finish_squashed).
    Refuses an unread feature issue; the finish of an agent without an identity,
    which sends nothing, goes on.
    Refuses, where agents have an identity, a feature another orchestrator owns (check_owner),
    a message holding a Task: trailer or closing words,
    and an unfinished task that is cancelled, blocked or without its task folder or message."""
    style.next_step("run `epc next`")
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    check_trailers(task, branch, message)
    repo = task.repo
    usage = tracking.finish_command(task, tracking.BRANCH, tracking.MESSAGE)
    start_fix = f"run `epc task start {task}`"
    given = tracking.MESSAGE if message is not None else None
    issue = unread = None
    try:
        session, issue, titled = task_issue(ws, task)
    except tracking.Unread as error:
        waiting = environment.agent_session() and not agent.has_identity(ws.root)
        if error.host and not waiting:
            again = tracking.finish_command(task, branch, given)
            tracking.failed_read(error.reference, error.reason, again)
        branch = branch or worktree.task_feature(ws, repo, task, usage, start_fix)
        unread = error
    else:
        titled_refusal(issue, task, titled, branch)
        check_owner(session, issue, rerun=tracking.finish_command(task, titled, given))
        branch = titled
    if issue is not None:
        check_fences(issue.body, issue.reference)
        lines = body.lines_of(issue.body)[0]
        held = tracking.task_lines(lines, repo).get(task)
        # The finish would add a second line beside it.
        if held is None and (fix := tracking.unread_fix(lines, task)):
            raise Failure(f"{issue.reference} lists no task {task}: {fix}")
    rerun = tracking.finish_command(task, branch)
    commit = worktree.task_commit(ws, repo, branch, task)
    if issue is not None and commit is None:
        check_going(ws, issue, task)
    if unread is not None:
        then = (
            f"the finish of {task} on {branch} goes on"
            if commit is None
            else f"{task} on {branch} stays"
        )
        unread_note(unread, task, then, tracking.finish_command(task, branch))
    if commit is None and not (layout.path(ws, repo, branch, task) / ".git").exists():
        worktree.check_gone(ws, repo, layout.path(ws, repo, branch, task))
        raise Failure(f"{task} has no worktree on {branch}; {start_fix}")
    if commit is None:
        rerun = tracking.finish_command(task, branch, tracking.MESSAGE)
        if message is None:
            raise Failure(f"{task} is unfinished; give `-m {tracking.MESSAGE}`")
        check_closing(layout.path(ws, repo, branch, task), task, branch, message)
    with finishing(ws, repo, branch, task, rerun):
        if commit is not None:
            return finish_squashed(ws, repo, task, branch, commit)
        assert message is not None  # refused above where the task is unfinished
        return squash_task(ws, task, message, branch, noted=unread is not None)


def struck(text: str, reference: str, task: layout.Task, item: str, status: str) -> str:
    """Refuses a finished task, naming the `git revert` of its commit."""
    index, line = entry(text, reference, task, item)
    if line.rank == fields.DONE:
        raise ValueError(finished_refusal(task, line.status))
    if line.rank == fields.CANCELLED:
        return text
    lines = Body(text)
    lines.lines[index] = fields.TaskLine(task.name, line.title, status).text()
    lines.lines = dropped_section(lines.lines, task)
    return lines.text()


def drop(ws: layout.Workspace, repo: str, feature: str, task: str, rerun: str) -> None:
    """Removes task's folder and branch, and prints the head dropped."""
    dropping = worktree.discarding(ws, repo, feature, rerun, task)
    failed = worktree.discard(ws, repo, feature, dropping, rerun)
    if failed:
        raise Failure("; ".join(failed))


def cancel(
    task: str,
    reason: str,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Prints the dropped branch's head.
    Waits for a finish of task, and refuses a task whose commit is on the feature.
    After the feature's PR merged, only removes the task's folder and branch where one stands.
    Where agents have an identity, refuses before any removal
    a feature another orchestrator owns (check_owner),
    and a feature whose Owner line stays unchecked while the agents' login is unread."""
    reason = items.one_line(reason, "--reason", "why the task ends")
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    repo = task.repo
    rerun = f"epc task cancel {task} " + shlex.join(["--reason", reason])
    found = tracking.feature_issue(ws, repo, task.number, command=None, rerun=rerun)
    session, issue, titled = found
    merged = worktree.merged_by(found, rerun)
    here = has_ref(layout.path(ws, repo), f"refs/heads/{task_branch(titled, task)}")
    if merged and (here or layout.path(ws, repo, titled, task).exists()):
        check_owner(session, issue, rerun=rerun)
        with finishing(ws, repo, titled, task, rerun, wait=True):
            drop(ws, repo, titled, task, rerun)
        return 0
    if issue.state != "open":
        worktree.check_going_on(ws, repo, found, "a task", rerun)
    item = tracking.fix_item(ws, issue)
    status = fields.cancelled_status(reason)
    try:
        _, line = entry(issue.body, issue.reference, task, item)
        struck(issue.body, issue.reference, task, item, status)
    except ValueError as error:
        raise Failure(str(error)) from None
    check_owner(session, issue, rerun=rerun)
    with finishing(ws, repo, titled, task, rerun, wait=True):
        try:
            commit = worktree.landed_commit(ws, repo, titled, task, merged)
        except Failure as error:
            raise Failure(f"{error}; run `{rerun}` again") from None
        if commit is not None:
            finish = f"; to write its line, run `{tracking.finish_command(task, titled)}`"
            raise Failure(finished_refusal(task, commit[:12]) + ("" if merged else finish))
        drop(ws, repo, titled, task, rerun)
    if line.rank == fields.CANCELLED:
        print(f"{issue.reference} task {task}: {line.status}, already", file=out)
        return 0
    edit = Edit(None, struck, issue.reference, task, item, status)
    wrote = write(session, issue, edit, rerun)
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def view(task: str, cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    try:
        lines, _, _ = feature_view(ws, task.repo, task, f"epc task view {task}")
    except provider.HostError as error:
        raise Failure(f"cannot read {task}: {error}; run `epc task view {task}` again") from None
    print("\n".join(lines), file=out)
    return 0


def feature_view(
    ws: layout.Workspace, repo: str, task: layout.Task, again: str
) -> tuple[list[str], review.Review, list[review.Record]]:
    """(the lines of task's view, its Review, the records of that review).
    again: the command a failed read tells the user to run again."""
    from . import review

    session, issue, titled = tracking.feature_issue(
        ws, repo, task.number, command=None, rerun=again
    )
    fix = tracking.fix_item(ws, issue)
    try:
        index, line = entry(issue.body, issue.reference, task, fix)
    except ValueError as error:
        raise Failure(str(error)) from None
    lines = Body(issue.body).lines
    end = index + 1
    while end < len(lines) and lines[end].strip() and lines[end][:1].isspace():
        end += 1
    issues = tracking.Issues(session, [issue.repo])
    base = tracking.base_branch(issues, issue, ws, repo)
    based = issues.feature(base, issue.repo)
    out = [
        *lines[index:end],
        f"feature: {issue.reference}, {titled}",
        f"base: {base}" + (f", {based.reference}" if based else ""),
    ]
    waits = waits_line(ws, task, (session, issue, titled))
    out += [waits] if waits else []
    reviewed = review.Review(session, issue, task.name, task, task=task)
    records = review.held_records(reviewed)
    if line.rank == fields.DONE:
        out.append(f"commit: {line.status}")
    elif line.rank != fields.CANCELLED:
        missing = (
            f"once {line.blocker} clears, run `epc task unblock {task}`"
            if line.blocked
            else f"run `epc task start {task}`"
        )
        place, reviewed.spans = checkout_lines(ws, repo, issue.repo, titled, task, lambda: missing)
        out += place
        heads = review.last_heads([held for record in records for held in record.rounds])
        for span in reviewed.spans:
            since = review.since(span, heads)
            out.append(f"range: {review.short(since)}..{review.short(span.head)}")
    held = task_sections(lines).get(task.name)
    if held:
        out += ["", *body.blocks([f"## {body.title(lines[held[0]])}"], body.content(lines, held))]
    else:
        out += ["", "section: none"]
    out.append("")
    for held in review.record_lines("task review", reviewed.name, records):
        out += held
    out += review.decisions(session, issue) + review.epic_decisions(session, issue)
    return out, reviewed, records


def checkout_lines(
    ws: layout.Workspace,
    repo: str,
    own: str,
    feature: str,
    task: layout.Task,
    missing: Callable[[], str],
) -> tuple[list[str], list[review.Span]]:
    """(the lines of task's worktree and branch, the span of its change; none without a change).
    own: the owner/repo of repo.
    missing() returns the fix for a missing worktree git holds no record of."""
    from . import review

    primary, named = layout.path(ws, repo), task_branch(feature, task)
    place = layout.path(ws, repo, feature, task)
    if (place / ".git").exists():
        out = [f"worktree: {place}"]
    else:
        record = worktree.gone_at(ws, repo, place)
        out = [f"worktree: none; {layout.gone_line(primary, record) if record else missing()}"]
    if has_ref(primary, f"refs/heads/{named}"):
        out.append(f"branch: {named}")
    span = review.task_span(ws, task, feature)
    return out, [review.Span(own, primary, *span)] if span else []
