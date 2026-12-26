"""`epc task` commands: a task's line and section in its feature issue, and its worktree."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from typing import TextIO

from . import body
from . import commit_message
from . import config
from . import epic
from . import fields
from . import items
from . import layout
from . import membership
from . import provider
from . import tracking
from . import worktree
from .feature import finish_squashed
from .feature import finishing
from .feature import squash_task
from .git import Failure
from .git import default_base
from .git import git
from .git import has_ref
from .git import is_ancestor
from .git import task_branch
from .items import Edit
from .worktree import chosen_repos
from .worktree import current_repo
from .worktree import item_of
from .worktree import item_repo
from .worktree import task_named

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable


TASK_TRAILER = re.compile(r"Task:(.*)", re.IGNORECASE)
STATUS_IN_TITLE = "holds a task's status after its colon; reword the title"


def title_of(title: str) -> str:
    held = items.one_line(title, "--title", "the task's title")
    if fields.holds_status(held):
        raise Failure(f"--title {held!r} {STATUS_IN_TITLE}")
    return held


def section_text(path: str | Path) -> list[str]:
    """Refuses an unreadable or empty file, and, outside a fenced block, a section opening
    or a Waits for entry that is no task id."""
    text = items.file_text(path, "the task's section")
    lines = body.trimmed(text.replace("\r\n", "\n").split("\n"))
    for index in body.unfenced(lines):
        if body.HEADING.match(lines[index]):
            raise Failure(
                f"--file {path} holds the section opening {lines[index].strip()!r}; "
                "epc writes the task's opening; write a ## heading as ###, or drop a <details> line"
            )
    for entry in fields.waits_for(unfenced_within(lines, 0, len(lines))):
        if not fields.WAIT.fullmatch(entry):
            raise Failure(
                f"--file {path} has the Waits for entry {entry!r}; name each task {fields.NAME_FORM}, "
                f"or {fields.OWNED_FORM} in another repo, and drop the line for a task that waits for none"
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


def uncoded_refusal(lines: list[str], reference: str, task: layout.Task) -> str | None:
    """The refusal of a line under Tasks holding task's name outside code; None without one."""
    held = tracking.uncoded_lines(lines).get(task.name)
    return f"{reference} lists no task {task}: {tracking.coding_fix(held)}" if held else None


def entry(text: str, reference: str, task: layout.Task, item: str) -> tuple[int, fields.TaskLine]:
    """Returns (index, the line) of task in text.
    Refuses a task without a line.
    item: the feature issue as a fix names it."""
    lines = body.lines_of(text)[0]
    entries = tracking.task_lines(lines, task.repo)
    if task not in entries:
        if refusal := uncoded_refusal(lines, reference, task):
            raise ValueError(refusal)
        raise ValueError(
            f"{reference} lists no task {task}; its tasks: {listed(entries)}; run "
            f"`epc task add {item} --title <title>`"
        )
    return entries[task]


def open_entry(
    text: str, reference: str, task: layout.Task, item: str, verb: str
) -> tuple[int, fields.TaskLine]:
    """Refuses a finished task, naming its commit, and a cancelled task."""
    index, line = entry(text, reference, task, item)
    if line.rank == fields.DONE:
        raise ValueError(
            f"{task} is finished as {line.status} and stays: for more work, "
            f"run `epc task add {item} --title <title>`"
        )
    if line.rank == fields.CANCELLED:
        raise ValueError(
            f"{task} is {line.status}; nothing to {verb}: for its work, run "
            f"`epc task add {item} --title <title>`"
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
    index, line = open_entry(text, reference, task, item, "edit")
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


def with_status(
    text: str, reference: str, task: layout.Task, item: str, status: str, verb: str
) -> str:
    index, line = open_entry(text, reference, task, item, verb)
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
            f"{issue.reference}: its task lines went unwritten: {error}; run `{rerun}` again"
        ) from None


def patch_refusal(ws: layout.Workspace, task: layout.Task) -> str:
    """Returns the refusal of a patch's task, naming the steps that give the patch a feature issue.
    Where only features hold its task commits, names each feature's task."""
    repo = task.repo
    found = worktree.task_features(ws, repo, task)
    if len(found) == 1:
        fix = tracking.patch_fix(ws, repo, found[0], held=True)
    elif found:
        fix = tracking.patch_fix(ws, repo, held=True)
    else:
        patches, features = tracking.squashed_patches(ws, repo)
        if not patches and features:
            adds = "run " + ", or ".join(
                f"`epc task add {tracking.fix_item(ws, issue)} --title <title>`"
                for _, issue in features
            )
            if len(features) == 1:
                branch, issue = features[0]
                return (
                    f"{task} of {branch} is {repo}#{issue.number}.1 of {issue.reference}, finished; for more work, "
                    + adds
                )
            held = ", ".join(
                f"{branch} as {repo}#{issue.number}.1 of {issue.reference}"
                for branch, issue in features
            )
            return f"{task} is finished on the features {held}; for more work, {adds}"
        fix = (
            tracking.patch_fix(ws, repo, patches[0], squashed=True, held=False)
            if len(patches) == 1
            else tracking.patch_fix(ws, repo, squashed=bool(patches) or None, held=False)
        )
    return f"{task} is a patch's task, which has no line; {fix}"


def task_issue(
    ws: layout.Workspace, task: layout.Task, rerun: str
) -> tuple[str, int, provider.Session, provider.Details, str]:
    """Returns (repo, issue number, session, feature issue, branch) of task; refuses a patch's task.
    rerun: the command a failed read names to run again."""
    repo, number = task.repo, task.number
    if task.patch:
        raise Failure(patch_refusal(ws, task))
    return (repo, number, *tracking.feature_issue(ws, repo, number, command=None, rerun=rerun))


def feature_repo(
    ws: layout.Workspace,
    text: str,
    named: tuple[provider.GitHub | None, str | None, int] | None,
    cwd: Path,
) -> str:
    if named is not None and named[1] is not None:
        return item_repo(ws, text, named, [], cwd)
    here = current_repo(ws, cwd)
    if here is None:
        raise Failure(
            f"{text} names a feature of the repo holding the current directory; run `epc task add` in a "
            f"checkout of its repo, of {', '.join(ws.repos) or 'none'}"
        )
    return chosen_repos(ws, [here], cwd)[0]


def add_command(feature: str, title: str, path: str | Path | None, after: str | None) -> str:
    flags = [
        *(["--title", title] if title else []),
        *(["--file", str(path)] if path else []),
        *(["--after", str(after)] if after else []),
    ]
    return "epc task add " + shlex.join([feature, *flags])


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
    section = section_text(path) if path is not None else None
    named = item_of(feature)
    repo = feature_repo(ws, feature, named, cwd)
    if named is not None:
        session, issue, _ = tracking.feature_issue(
            ws,
            repo,
            named[2],
            named[1] is None,
            "task add",
            rerun=add_command(feature, title, path, after),
        )
    else:
        host, own = tracking.served(ws, repo)
        if host is None:
            raise Failure(
                f"the origin of {repo} is on a host epc has no provider for; {tracking.NO_PROVIDER}"
            )
        try:
            session = provider.session_of(host, ws.root)
            issue = tracking.Issues(session, [own]).feature(feature, own)
        except provider.HostError as error:
            raise Failure(
                f"the feature issue of {feature} went unread: {error}; run `{add_command(feature, title, path, after)}` "
                "again once the host answers"
            ) from None
        if issue is None:
            raise Failure(
                f"{feature} has no feature issue in {own}: a patch's one task is "
                f"{tracking.patch_task(repo)}; {tracking.patch_fix(ws, repo, feature)}"
            )
    edit = Edit(None, added, issue.reference, repo, issue.number, title, section, after)
    write(session, issue, edit, add_command(feature, title, path, after))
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
    section = section_text(path) if path is not None else None
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    again = "epc task edit " + shlex.join(
        [
            task,
            *(["--title", title] if title is not None else []),
            *(["--file", str(path)] if path is not None else []),
        ]
    )
    _, _, session, issue, _ = task_issue(ws, task, again)
    item = tracking.fix_item(ws, issue)
    wrote = write(
        session, issue, Edit(None, edited, issue.reference, task, item, title, section), again
    )
    print(f"{issue.reference} task {task}: {'edited' if wrote else 'already as given'}", file=out)
    return 0


def blocker(item: str, task: str, issue: provider.Details) -> str:
    """Refuses the feature issue of task as its blocker."""
    named = item_of(item)
    if named is None:
        raise Failure(f"{item!r} names no issue or PR: give <n>, <owner>/<repo>#<n> or its URL")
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
    _, _, session, issue, _ = task_issue(ws, task, again)
    status = fields.blocked_status(blocker(item, task, issue))
    item = tracking.fix_item(ws, issue)
    wrote = write(
        session, issue, Edit(None, with_status, issue.reference, task, item, status, "block"), again
    )
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def unblock(task: str, cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    repo, _, session, issue, branch = task_issue(ws, task, f"epc task unblock {task}")
    item = tracking.fix_item(ws, issue)
    held = has_ref(layout.path(ws, repo), f"refs/heads/{task_branch(branch, task)}")
    status = fields.STARTED_STATUS if held else fields.PLANNED_STATUS

    def unblocked(text: str) -> str:
        _, line = open_entry(text, issue.reference, task, item, "unblock")
        if not line.blocked:
            raise ValueError(
                f"{task} reads {line.status}, no {fields.BLOCKED.rstrip()}; nothing to unblock"
            )
        return with_status(text, issue.reference, task, item, status, "unblock")

    write(session, issue, Edit(None, unblocked), f"epc task unblock {task}")
    print(f"{issue.reference} task {task}: {status}", file=out)
    return 0


def unread_note(error: tracking.Unread, task: str, then: str, command: str, also: str = "") -> str:
    """error: a tracking.Unread.
    then: what continues unchecked.
    command: the `epc` command that redoes the check.
    also: what else went unread."""
    rerun = f": run `{command}` again once the host answers" if error.host else ""
    return f"epc: {error.reference} went unread: {error.reason}{also}; {then} unchecked{rerun}"


def titled_refusal(issue: provider.Details, task: str, titled: str, branch: str | None) -> None:
    if branch is not None and branch != titled:
        raise Failure(
            f"{issue.reference}, the issue of {task}, names the branch {titled} in its title; "
            f"pass {titled} or no branch"
        )


def blocked(task: str, status: str) -> None:
    if status.startswith(fields.BLOCKED):
        raise Failure(f"{task} is {status}; once it clears, run `epc task unblock {task}`")


def start_issue(
    ws: layout.Workspace, repo: str, task: layout.Task, branch: str | None
) -> tuple[provider.Session, provider.Details, str] | None:
    """Returns (session, feature issue, branch) of task;
    a given branch is checked against the issue's title.
    Returns None, with a warning, where the issue goes unread and branch is given.
    Refuses an unread issue without branch."""
    try:
        session, issue, titled = tracking.feature_issue(ws, repo, task.number, command=None)
    except tracking.Unread as error:
        if branch is None:
            rerun = (
                f"run `epc task start {task}` again once the host answers, or "
                if error.host
                else ""
            )
            raise Failure(
                f"{error.reference} went unread: {error.reason}; {rerun}run "
                f"`epc task start {task} <feature branch>`"
            ) from None
        print(
            unread_note(
                error,
                task,
                f"{task} goes on {branch}",
                f"epc task start {task} {shlex.quote(branch)}",
                f", and with it the Waits for of {task}",
            ),
            flush=True,
        )
        return None
    titled_refusal(issue, task, titled, branch)
    return session, issue, titled


class WaitError(Exception):
    """A Waits for entry that names no task, or whose task went unread (unread).
    task: the task the entry names; None for an entry naming none.
    fix: the fix where re-planning the task is none."""

    def __init__(
        self,
        why: str,
        unread: bool = False,
        task: layout.Task | None = None,
        fix: str | None = None,
        error: provider.HostError | None = None,
    ) -> None:
        super().__init__(why)
        self.why, self.unread, self.task, self.fix = why, unread, task, fix
        self.error = error
        self.entry = ""  # the entry as judge_waits names it


def unfenced_within(lines: list[str], start: int, end: int) -> list[str]:
    """Returns lines[start:end], each line of a fenced block blank."""
    outside = set(body.unfenced(lines))
    return [lines[index] if index in outside else "" for index in range(start, end)]


def waits_for(lines: list[str], task: layout.Task) -> list[str]:
    held = task_sections(lines).get(task.name)
    return fields.waits_for(unfenced_within(lines, held[0] + 1, held[1])) if held else []


def read_wait(
    ws: layout.Workspace,
    task: layout.Task,
    named: str,
    read: dict[tuple[str, int], tuple[provider.Session, provider.Details, str]],
) -> tuple[layout.Task, tuple[provider.Session, provider.Details, str], fields.TaskLine]:
    """Returns (waited task, feature_issue answer, task line) of named, a Waits for entry of task.
    Raises WaitError.
    read: (repo, issue number) -> feature_issue answer, filled as it reads."""
    entry = fields.WAIT.fullmatch(named)
    if entry is None:
        raise WaitError(f"no task id of the form {fields.NAME_FORM} or {fields.OWNED_FORM}")
    repo = task.repo if entry["own"] is None else worktree.origin_repo(ws, entry["own"])
    if repo is None:
        raise WaitError(worktree.NO_ORIGIN.format(own=entry["own"]), fix=worktree.ADD_REPO)
    waited = layout.Task(repo, entry["name"])
    if waited == task:
        raise WaitError("the task itself", task=waited)
    number = waited.number
    if waited.patch:
        raise WaitError("a patch's task, which has no line", task=waited)
    if (repo, number) not in read:
        try:
            read[repo, number] = tracking.feature_issue(ws, repo, number, command=None, closed=True)
        except tracking.Unread as error:
            raise WaitError(
                f"{error.reference} went unread: {error.reason}",
                unread=error.host,
                task=waited,
                error=error.error,
            ) from None
        except Failure as error:
            raise WaitError(str(error).split("; ")[0], task=waited) from None
    issue = read[repo, number][1]
    entries = tracking.task_lines(body.lines_of(issue.body)[0], repo)
    if waited not in entries:
        held = tracking.uncoded_lines(body.lines_of(issue.body)[0]).get(waited.name)
        fix = None if held is None else tracking.coding_fix(held)
        raise WaitError(f"{issue.reference} holds no line for {waited}", task=waited, fix=fix)
    return waited, read[repo, number], entries[waited][1]


def wait_status(line: fields.TaskLine) -> str:
    return f"finished as {line.status}" if line.rank == fields.DONE else line.status


def waits_line(
    ws: layout.Workspace,
    task: layout.Task,
    found: tuple[provider.Session, provider.Details, str],
) -> str | None:
    """Returns None for a Waits for without tasks."""
    read = {(task.repo, found[1].number): found}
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
    read: dict[tuple[str, int], tuple[provider.Session, provider.Details, str]],
) -> tuple[
    list[tuple[layout.Task, tuple[provider.Session, provider.Details, str], fields.TaskLine]],
    list[tuple[layout.Task, fields.TaskLine]],
]:
    """Judges whether the Waits for of task, in its feature issue, lets it start.
    Returns (each wait as read_wait gives it, (task, line) of each wait that is not finished).
    read: as for read_wait. Raises WaitError."""
    waits = []
    for named in waits_for(body.lines_of(issue.body)[0], task):
        try:
            waits.append(read_wait(ws, task, named, read))
        except WaitError as error:
            error.entry = str(error.task or named or "an empty entry")
            raise
    return waits, [(waited, line) for waited, _, line in waits if line.rank != fields.DONE]


def hold_waits(
    ws: layout.Workspace,
    task: layout.Task,
    found: tuple[provider.Session, provider.Details, str],
    rerun: str,
) -> None:
    """Refuses a Planned task until each task in its Waits for is finished:
    a line that is not finished refuses, naming each with its status;
    an entry naming no task refuses, naming `epc task edit`;
    an unread issue refuses, naming the rerun.
    Where a wait of repo belongs to another feature, fetches origin as `epc feature merge` does.
    Where a branch of the feature's stack holds that commit and the feature branch lacks it,
    refuses, naming the merges, lower branches of the stack first.
    found: the feature_issue answer of task's issue."""
    session, issue, branch = found
    repo = task.repo
    replan = f"run `epc task edit {task} --file <section>` to re-plan the task"
    try:
        waits, unmet = judge_waits(ws, task, issue, {(repo, issue.number): found})
    except WaitError as error:
        if error.unread:
            raise Failure(
                f"{task} waits for {error.entry}: {error.why}; run `{rerun}` again once the host answers"
            ) from None
        raise Failure(
            f"the Waits for of {task} names {error.entry}: {error.why}; {error.fix or replan}"
        ) from None
    if unmet:
        shown = ", ".join(f"{waited} ({wait_status(line)})" for waited, line in unmet)
        struck = any(line.rank == fields.CANCELLED for _, line in unmet)
        fix = replan if struck else f"run `{rerun}` once they finish"
        raise Failure(f"{task} waits for {shown}; {fix}")
    primary = layout.path(ws, repo)
    feature = f"refs/heads/{branch}"
    if not has_ref(primary, feature) or all(waited.repo != repo for waited, *_ in waits):
        return
    others = any(
        waited.repo == repo and held_issue.key != issue.key
        for waited, (_, held_issue, _), _ in waits
    )
    if others and worktree.has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        except Failure as error:
            raise Failure(
                f"{str(error).splitlines()[0]}; run `{rerun}` again once origin answers"
            ) from None
    lacking = []
    for waited, (held_session, held_issue, held_branch), line in waits:
        if waited.repo != repo:
            continue
        commit = None
        if held_issue.key != issue.key and held_issue.state != "open":
            try:
                commit = merge_commit(held_session, held_issue, held_branch)
            except provider.HostError as error:
                raise Failure(
                    f"the PRs of {held_branch}, which {task} waits on, went unread: {error}; run `{rerun}` "
                    "again once the host answers"
                ) from None
        commit = commit_of(primary, commit or line.status)
        if commit is not None and not is_ancestor(primary, commit, feature):
            lacking.append((waited, commit))
    if not lacking:
        return
    stack = stack_of(session, issue, primary, repo, rerun)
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
        f"{branch} lacks the work of {', '.join(held)}, which {task} waits for and {stack[lowest][0]} "
        f"holds; run {', then '.join(merges)}"
    )


def merge_commit(session: provider.Session, issue: provider.Details, branch: str) -> str | None:
    """Returns None until a PR merges."""
    pulls = [
        pull
        for pull in session.head_pulls(issue.repo, branch)
        if pull.state == "merged" and membership.belongs(session, pull, issue)
    ]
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
    session: provider.Session, issue: provider.Details, primary: Path, repo: str, rerun: str
) -> list[tuple[str, str]]:
    """Returns (branch, ref) of each branch in the stack of issue's feature in the repo of primary:
    its Base, each Base below, then the repo's base branch.
    A Base is skipped where its feature issue closed, its PR merged (tracking.merged_base)
    or the repo lacks it."""
    issues, names, seen, current = tracking.Issues(session, [issue.repo]), [], {issue.key}, issue
    try:
        while current is not None:
            named = tracking.base_named(issues, current)
            if named is None:
                break
            branch, found = named
            gone = found is not None and found.state != "open"
            if not gone:
                merged = tracking.merged_base(issues, issue.repo, branch, found)
                gone, found = (True, merged[1]) if merged is not None else (False, found)
            if not gone:
                names.append(branch)
            current = found if found is not None and found.key not in seen else None
            if current is not None:
                seen.add(current.key)
    except provider.HostError as error:
        raise Failure(
            f"the Base of {current.reference} went unread: {error}; run `{rerun}` "
            "again once the host answers"
        ) from None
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


def check_owner(
    session: provider.Session,
    issue: provider.Details,
    going: str | None = None,
    rerun: str | None = None,
) -> None:
    """Refuses, with the agents' app, a feature whose issue's Owner line names another orchestrator.
    An unread agents' bot warns with going, naming the caller's step that continues;
    otherwise refuses, naming rerun."""
    try:
        refusal = tracking.owned_body(session, issue)
    except provider.HostError as error:
        if going is None:
            then = (
                f"then run `{rerun}` again"
                if error.status in (200, 401)
                else f"run `{rerun}` again once the host answers"
            )
            raise Failure(f"the agents' bot went unread: {error}; {then}") from None
        print(
            f"epc: the agents' bot went unread: {error}; {going}, its Owner line unchecked",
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
            f"{task} is {line.status} and this workspace lacks its task branch; leave the task, or at the "
            f"user's word run `epc task start {task} --take` from the head of {branch}"
        )


def start(
    task: str, branch: str | None = None, cwd: str | Path | None = None, take: bool = False
) -> int:
    """With the agents' app, refuses a feature another orchestrator owns (check_owner),
    one that none owns
    and a task under way elsewhere (check_elsewhere); take starts from the branch's head."""
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    repo = task.repo
    found = None
    rerun = f"epc task start {task}" + (f" {shlex.quote(branch)}" if branch else "")
    if task.patch:
        branch = branch or worktree.task_feature(ws, repo, task, f"epc task start {task} <branch>")
        tracking.check_patch(ws, repo, branch, task)
    else:
        found = start_issue(ws, repo, task, branch)
    if found is not None:
        session, issue, branch = found
        fix = tracking.fix_item(ws, issue)
        try:
            _, line = open_entry(issue.body, issue.reference, task, fix, "start")
        except ValueError as error:
            raise Failure(str(error)) from None
        blocked(task, line.status)
        check_owner(session, issue, f"{task} goes on {branch}")
        if session.app() and tracking.owner_of(issue.body) is None:
            raise Failure(
                f"{issue.reference} holds no Owner line, so no orchestrator owns {branch}; "
                f"run `{shlex.join(['epc', 'feature', 'start', fix])}`"
            )
        if line.rank == fields.PLANNED:
            hold_waits(ws, task, found, rerun)
        if not take and session.app():
            check_elsewhere(ws, task, branch, line)
    else:
        assert branch is not None  # a patch's is derived; start_issue refuses without one
        fix = shlex.join([branch] if len(ws.repos) == 1 else [branch, "--repo", repo])
    worktree.check_feature_folder(ws, repo, branch, fix)
    failed = worktree.add_task(ws, repo, branch, task)
    if found is not None and (layout.path(ws, repo, branch, task) / ".git").exists():
        try:
            tracking.start(session, issue, task)
        except tracking.Owned:
            tracking.owned_after(failed)
            raise
    if failed:
        raise Failure("; ".join(failed))
    return 0


def check_trailers(
    task: str,
    branch: str | None,
    message: str | None,
    path: str | Path | None = None,
    epic_name: str | None = None,
) -> None:
    """Refuses a message whose last paragraph holds a Task: trailer.
    Names the message without it, and a patch's given path and epic_name;
    a patch's task without path names --file <sections>."""
    if message is None:
        return
    lines = commit_message.message_lines(message)
    blank = max((index for index, line in enumerate(lines) if not line.strip()), default=0)
    held = [line for line in lines[blank + 1 :] if blank and TASK_TRAILER.fullmatch(line)]
    if not held:
        return
    kept = "\n".join(
        lines[: blank + 1] + [line for line in lines[blank + 1 :] if line not in held]
    ).rstrip()
    shown = kept if "\n" not in kept else tracking.Placeholder("<the message without it>")
    fix = tracking.finish_command(
        task, branch, shown, tracking.SECTIONS if path is None else str(path), epic_name
    )
    raise Failure(f"the message holds the trailer `{held[0]}`, which epc adds; run `{fix}`")


def finish(
    task: str,
    message: str | None = None,
    branch: str | None = None,
    path: str | Path | None = None,
    epic_name: str | None = None,
    cwd: str | Path | None = None,
) -> int:
    """A task whose trailer the branch or origin holds is not committed again
    (feature.finish_squashed).
    A patch's first task commit opens its PR, writing into it the sections of the file at path
    and the epic epic_name names (opening).
    Refuses, with the agents' app, a feature another orchestrator owns (check_owner),
    a message holding a Task: trailer, path or epic_name for a feature's task,
    a cancelled or blocked task, and an unfinished task without its task folder or message."""
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    check_trailers(task, branch, message, path, epic_name)
    repo, patch = task.repo, task.patch
    if not patch and (path is not None or epic_name is not None):
        raise Failure(
            f"--file and --epic write a patch's PR; {task} is a task of a feature, whose PR takes its sections; "
            "run `epc pr body <pr> --file <sections>`"
        )
    sections = items.Sections(path) if path is not None else None
    usage = tracking.finish_command(task, tracking.BRANCH, tracking.MESSAGE)
    start_fix = f"run `epc task start {task}`"
    issue = unread = None
    if not patch:
        try:
            session, issue, titled = tracking.feature_issue(ws, repo, task.number, command=None)
        except tracking.Unread as error:
            branch = branch or worktree.task_feature(ws, repo, task, usage, start_fix)
            unread = error
        else:
            titled_refusal(issue, task, titled, branch)
            check_owner(session, issue, f"the finish of {task} on {titled} goes on")
            branch = titled
    else:
        branch = branch or worktree.task_feature(ws, repo, task, usage)
    if issue is not None:
        lines = body.lines_of(issue.body)[0]
        held = tracking.task_lines(lines, repo).get(task)
        # The finish would add a second line beside it.
        if held is None and (refusal := uncoded_refusal(lines, issue.reference, task)):
            raise Failure(refusal)
        if held is not None and held[1].rank == fields.CANCELLED:
            raise Failure(
                f"{task} is {held[1].status}; nothing to finish: for its work, run "
                f"`epc task add {tracking.fix_item(ws, issue)} --title <title>`"
            )
        if held is not None:
            blocked(task, held[1].status)
    rerun = tracking.finish_command(task, branch)
    commit = worktree.task_commit(ws, repo, branch, task, rerun)
    if unread is not None:
        then = (
            f"the finish of {task} on {branch} goes on"
            if commit is None
            else f"{task} on {branch} stays"
        )
        print(unread_note(unread, task, then, tracking.finish_command(task, branch)), flush=True)
    if commit is None and not (layout.path(ws, repo, branch, task) / ".git").exists():
        if issue is None and patch:
            start_fix = f"run `{shlex.join(['epc', 'task', 'start', task, branch])}`"
        worktree.check_gone(ws, repo, layout.path(ws, repo, branch, task))
        raise Failure(f"no task folder holds {task} on {branch}; {start_fix}")
    if commit is None and message is None:
        raise Failure(
            f"{task} is unfinished; run `{tracking.finish_command(task, branch, tracking.MESSAGE)}`"
        )
    found = (
        opening(ws, repo, task, branch, sections, epic_name, squashed=commit is not None)
        if patch
        else None
    )
    if commit is None:
        rerun = tracking.finish_command(task, branch, tracking.MESSAGE)
    with finishing(ws, repo, branch, task, rerun):
        if commit is not None:
            return finish_squashed(ws, repo, task, branch, commit, found)
        assert message is not None  # refused above where the task is unfinished
        return squash_task(ws, task, message, branch, found)


def opening(
    ws: layout.Workspace,
    repo: str,
    task: str,
    branch: str,
    sections: items.Sections | None,
    epic_name: str | None,
    squashed: bool = False,
) -> tracking.Opening | None:
    """Returns the tracking.Opening of the patch PR of branch that finishing task opens,
    or that its finish completes where squashed; None where no PR opens.
    Refuses a PR to open without sections, sections or epic_name where no PR opens,
    an epic no open milestone names, and unread items."""
    host, own = tracking.served(ws, repo)
    given = sections is not None or epic_name is not None
    if host is None:
        if given:
            raise Failure(
                f"the origin of {repo} is on a host epc has no provider for, so no PR opens; drop --file and "
                "--epic"
            )
        return None
    primary = layout.path(ws, repo)
    rerun = tracking.finish_command(
        task, branch, None if squashed else tracking.MESSAGE, epic=epic_name
    )
    waits = "" if squashed else "nothing committed: "
    named = None
    if epic_name is not None:
        named = membership.reference(epic_name, own)
        if named is None:
            raise Failure(f"--epic takes <n>, <owner>/<repo>#<n> or its URL: {epic_name!r}")
    try:
        session = provider.session_of(host, ws.root)
        issue = tracking.Issues(session, [own]).feature(branch, own)
        pulls = [
            pull
            for pull in session.head_pulls(own, branch)
            if membership.feature_named(pull) is None
        ]
        pull = membership.patch_pull(
            session, pulls, git("rev-parse", f"refs/heads/{branch}", cwd=primary)
        )
    except provider.HostError as error:
        raise Failure(
            f"the PRs of {branch} went unread: {error}; {waits}run `{rerun}` again once the host "
            "answers"
        ) from None
    held = issue or pull
    if held is not None and given:
        what, item = (
            ("the feature issue", "<pr>")
            if issue is not None
            else ("the PR", tracking.fix_item(ws, held))
        )
        raise Failure(
            f"{branch} has {what} {held.reference}, so the finish opens no PR; drop --file and --epic, then "
            f"run `epc pr body {item} --file <sections>`"
        )
    if held is not None:
        return None
    if sections is None:
        raise Failure(
            f"the finish of {task} opens the PR of {branch}; run `{rerun}"
            + (" [--epic <epic>]" if epic_name is None else "")
            + "`"
        )
    if named is None:
        if sections.closes:
            raise Failure(
                f"--file holds {sections.closes[0]!r}, and a PR without an Epic line would read it "
                "as its feature issue; drop the Closes lines, or pass --epic <epic>"
            )
        return tracking.Opening(None, sections)
    try:
        known = membership.key(named) in epic.milestone_epics(session, [own, named[0]])
    except provider.HostError as error:
        raise Failure(
            f"the epics of {own} went unread: {error}; {waits}run `{rerun}` again once the host "
            "answers"
        ) from None
    if not known:
        repos = " or ".join(dict.fromkeys([own, named[0]]))
        raise Failure(
            f"--epic {epic_name} names no epic: no open milestone of {repos} holds the line "
            f"Epic: {named[0]}#{named[1]}; pass the epic an open milestone names, or drop --epic"
        )
    return tracking.Opening(named, sections, epic_name)


def struck(text: str, reference: str, task: layout.Task, item: str, status: str) -> str:
    """Refuses a finished task, naming the `git revert` of its commit."""
    index, line = entry(text, reference, task, item)
    if line.rank == fields.DONE:
        raise ValueError(
            f"{task} is finished as {line.status} and stays: to undo the "
            f"task, run `git revert {line.status}` in a task of its own"
        )
    if line.rank == fields.CANCELLED:
        return text
    lines = Body(text)
    lines.lines[index] = fields.TaskLine(task.name, line.title, status).text()
    lines.lines = dropped_section(lines.lines, task)
    return lines.text()


def cancel(
    task: str,
    reason: str,
    branch: str | None = None,
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Prints the dropped branch's head.
    With the agents' app, refuses before any removal
    a feature another orchestrator owns (check_owner),
    and a feature whose Owner line stays unchecked while the agents' bot is unread.
    A patch's task cancels as cancel_patch does."""
    reason = items.one_line(reason, "--reason", "why the task ends")
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    repo = task.repo
    if task.patch:
        return cancel_patch(ws, repo, task, reason, branch, out)
    rerun = cancel_command(task, branch, reason)
    session, issue, titled = tracking.feature_issue(
        ws, repo, task.number, command=None, rerun=rerun
    )
    titled_refusal(issue, task, titled, branch)
    item = tracking.fix_item(ws, issue)
    status = fields.cancelled_status(reason)
    try:
        _, line = entry(issue.body, issue.reference, task, item)
        struck(issue.body, issue.reference, task, item, status)
    except ValueError as error:
        raise Failure(str(error)) from None
    check_owner(session, issue, rerun=rerun)
    failed = worktree.discard(
        ws, repo, titled, worktree.discarding(ws, repo, titled, rerun, task), rerun
    )
    if failed:
        raise Failure("; ".join(failed))
    if line.rank == fields.CANCELLED:
        print(f"{issue.reference} task {task}: {line.status}, already", file=out)
        return 0
    wrote = write(session, issue, Edit(None, struck, issue.reference, task, item, status), rerun)
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def cancel_command(task: str, branch: str | None, reason: str) -> str:
    return f"epc task cancel {task} " + shlex.join(
        [*([branch] if branch else []), "--reason", reason]
    )


def patch_pull(
    ws: layout.Workspace, repo: str, branch: str, rerun: str
) -> tuple[provider.Session | None, provider.Details | None]:
    """Returns (session, the patch's PR of branch, which closed unmerged) in ws's repo.
    Returns (None, None) where origin has no provider, (session, None) where no PR exists.
    Refuses unread PRs, a branch with a feature issue, and an open or merged PR.
    rerun: the command to run again once the host answers."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return None, None
    primary = layout.path(ws, repo)
    head = (
        git("rev-parse", f"refs/heads/{branch}", cwd=primary)
        if has_ref(primary, f"refs/heads/{branch}")
        else None
    )
    try:
        session = provider.session_of(host, ws.root)
        issue = tracking.Issues(session, [own]).feature(branch, own)
        pulls = [
            pull
            for pull in session.head_pulls(own, branch)
            if membership.feature_named(pull) is None
        ]
        pull = membership.patch_pull(session, pulls, head)
    except provider.HostError as error:
        raise Failure(
            f"the PRs of {branch} went unread: {error}; run `{rerun}` again once the host answers"
        ) from None
    if issue is not None:
        raise Failure(
            f"{branch} has the feature issue {issue.reference}, which holds its tasks; run "
            "`epc task cancel <task> --reason <text>`"
        )
    if pull is not None and pull.state in ("open", "draft"):
        raise Failure(
            f"{pull.reference}, the PR of {branch}, is open; to re-plan the patch, run "
            f"`epc plan add <epic> --pr {tracking.fix_item(ws, pull)}`"
        )
    if pull is not None and pull.state == "merged":
        raise Failure(
            f"{pull.reference}, the PR of {branch}, merged; a finished task stays: run "
            f"`epc worktree remove {shlex.quote(branch)}`"
        )
    return session, pull


def cancel_patch(
    ws: layout.Workspace, repo: str, task: str, reason: str, branch: str | None, out: TextIO
) -> int:
    """Where the patch's PR closed unmerged, comments reason on it unless a comment holds it.
    Then removes the patch's worktrees and branches, dropping their work;
    with no PR, removes the task worktree and branch only."""
    branch = branch or worktree.task_feature(
        ws, repo, task, f"epc task cancel {task} <branch> --reason <text>"
    )
    rerun = cancel_command(task, branch, reason)
    session, pull = patch_pull(ws, repo, branch, rerun)
    dropping = worktree.discarding(ws, repo, branch, rerun, None if pull else task)
    if pull is not None:
        assert session is not None
        items.comment_reason(session, pull, reason, rerun, out)
    failed = worktree.discard(ws, repo, branch, dropping, rerun)
    if failed:
        raise Failure("; ".join(failed))
    print(f"epc: cancelled {task} of {branch}", file=out)
    return 0


def view(
    task: str, branch: str | None = None, cwd: str | Path | None = None, out: TextIO = sys.stdout
) -> int:
    ws = worktree.load(cwd)
    task = task_named(ws, task, cwd)
    repo = task.repo
    try:
        if task.patch:
            lines = patch_view(ws, repo, task, branch)
        else:
            lines = feature_view(ws, repo, task, branch)
    except provider.HostError as error:
        raise Failure(
            f"{error}; run `{shlex.join(['epc', 'task', 'view', task, *([branch] if branch else [])])}` "
            "again once the host answers"
        ) from None
    print("\n".join(lines), file=out)
    return 0


def feature_view(
    ws: layout.Workspace, repo: str, task: layout.Task, branch: str | None
) -> list[str]:
    from . import review

    session, issue, titled = tracking.feature_issue(
        ws,
        repo,
        task.number,
        command=None,
        closed=True,
        rerun=shlex.join(["epc", "task", "view", task, *([branch] if branch else [])]),
    )
    titled_refusal(issue, task, titled, branch)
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
            f"once it clears, run `epc task unblock {task}`"
            if line.blocked
            else f"run `epc task start {task}`"
        )
        out += checkout_lines(
            ws,
            repo,
            titled,
            task,
            review.last_heads([held for record in records for held in record.rounds]).get(
                issue.repo.lower()
            ),
            lambda: missing,
        )
    held = task_sections(lines).get(task.name)
    if held:
        out += ["", *body.blocks([f"## {body.title(lines[held[0]])}"], body.content(lines, held))]
    else:
        out += ["", "section: none"]
    out.append("")
    for held in review.record_lines("task review", records):
        out += held
    return out + review.decisions(session, issue) + review.epic_decisions(session, issue)


def patch_view(ws: layout.Workspace, repo: str, task: str, branch: str | None) -> list[str]:
    from . import review

    branch = branch or worktree.task_feature(ws, repo, task, f"epc task view {task} <branch>")
    if task != tracking.patch_task(repo):
        tracking.check_patch(ws, repo, branch, task)
    out = [f"{task} of {branch}"]
    host, own = tracking.served(ws, repo)
    pull = session = None
    if host is not None:
        session = provider.session_of(host, ws.root)
        issue = tracking.Issues(session, [own]).feature(branch, own)
        if issue is not None:
            raise Failure(
                f"{branch} has the feature issue {issue.reference}, which holds its tasks; run "
                f"`epc task view {repo}#{issue.number}.<k>`"
            )
        primary = layout.path(ws, repo)
        head = (
            git("rev-parse", f"refs/heads/{branch}", cwd=primary)
            if has_ref(primary, f"refs/heads/{branch}")
            else None
        )
        pulls = [
            pull
            for pull in session.head_pulls(own, branch)
            if membership.feature_named(pull) is None
        ]
        pull = membership.patch_pull(session, pulls, head)
    out.append(f"pr: {pull.reference}" if pull else "pr: none")

    def missing() -> str:
        if session is not None and tracking.patch_squashed(
            tracking.Issues(session, [own]), ws, repo, branch
        ):
            return f"{task} is on {branch}; {tracking.patch_fix(ws, repo, branch, squashed=True, held=False)}"
        return f"run `{shlex.join(['epc', 'task', 'start', task, branch])}`"

    out += checkout_lines(ws, repo, branch, task, None, missing)
    return out + (review.epic_decisions(session, pull) if pull and session else [])


def checkout_lines(
    ws: layout.Workspace,
    repo: str,
    feature: str,
    task: str,
    reviewed: str | None,
    missing: Callable[[], str],
) -> list[str]:
    """missing() returns the fix for a missing worktree git holds no record of."""
    from . import review

    primary, named = layout.path(ws, repo), task_branch(feature, task)
    place = layout.path(ws, repo, feature, task)
    if (place / ".git").exists():
        out = [f"worktree: {place}"]
    else:
        record = worktree.gone_at(ws, repo, place)
        out = [f"worktree: none; {layout.gone_line(primary, record) if record else missing()}"]
    if not has_ref(primary, f"refs/heads/{named}"):
        return out
    head = git("rev-parse", f"refs/heads/{named}", cwd=primary)
    since = review.reached(primary, reviewed, head) or worktree.task_start(primary, feature, named)
    return out + [f"branch: {named}", f"range: {review.short(since)}..{review.short(head)}"]
