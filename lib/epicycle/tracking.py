"""The feature issue of a branch in a repo, its task lines, its base and its PR."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from typing import TYPE_CHECKING

from . import agent
from . import body
from . import config
from . import epic
from . import items
from . import layout
from . import membership
from . import provider
from .branches import default_base
from .branches import has_ref
from .branches import task_branch
from .layout import TASK
from .workspace import Failure
from .workspace import git

if TYPE_CHECKING:
    from collections.abc import Collection
    from collections.abc import Iterable
    from collections.abc import Iterator
    from collections.abc import Mapping
    from collections.abc import Sequence
    from pathlib import Path

TASKS = "Tasks"
# A task line: box, task name up to a space or colon, rest.
LINE = re.compile(r"- \[([ xX])\] ([^\s:]+)(.*)")
# A struck task line: task name, title, status.
STRUCK = re.compile(r"- ~~([^\s:~]+)\s*(.*?)~~:\s*(.*)")
BASE_LINE = re.compile(r"\s*-\s+Base:\s*(\S+).*")
OWNER_LINE = re.compile(r"\s*-\s+Owner:\s*`([^`\s]+)`\s*")
TOP_ITEM = re.compile(r"- \S")
SUMMARY = re.compile(r"[A-Za-z]+(?:\([^)]*\))?!?: (.+)")
PLANNED, STARTED, DONE, CANCELLED = range(4)
NO_PROVIDER = "epc task takes a repo whose origin is on a host epc supports: GitHub"


def summary(message: str) -> str:
    header = message.strip().split("\n", 1)[0].strip()
    match = SUMMARY.fullmatch(header)
    return match.group(1) if match else header


def title_branch(title: str) -> str | None:
    match = epic.FEATURE_TITLE.match(title)
    return match.group(1) if match else None


def started(branch: str, task: str) -> str:
    return f"In progress (`{task_branch(branch, task)}`)"


def title_status(rest: str) -> tuple[str, str]:
    """Returns (title, status); the status follows the line's last `: `."""
    if rest.startswith(":"):
        return "", rest[1:].strip()
    title, colon, status = rest.strip().rpartition(": ")
    return (title, status.strip()) if colon else (rest.strip(), "")


def task_lines(lines: list[str]) -> dict[str, tuple[int, str, int]]:
    """Returns task -> (line index, title, rank); a task's first line counts."""
    return {task: held[:3] for task, held in task_entries(lines).items()}


def task_entries(lines: list[str]) -> dict[str, tuple[int, str, int, str]]:
    """Returns task -> (line index, title, rank, status); a task's first line counts.
    The rank is Planned (status Planned or none), In progress (any other unchecked status),
    done (checked) or cancelled (struck)."""
    span = body.section(lines, TASKS)
    if span is None:
        return {}
    out = {}
    for index in body.unfenced(lines):
        line = lines[index].rstrip() if span[0] < index < span[1] else ""
        match, struck = LINE.fullmatch(line), STRUCK.fullmatch(line)
        if struck and struck.group(1) not in out:
            out[struck.group(1)] = (
                index,
                struck.group(2).strip(),
                CANCELLED,
                struck.group(3).strip(),
            )
        if not match or match.group(2) in out:
            continue
        title, status = title_status(match.group(3))
        rank = DONE if match.group(1) != " " else PLANNED if status in ("", "Planned") else STARTED
        out[match.group(2)] = index, title, rank, status
    return out


def status_of(rank: int, status: str) -> str:
    return status or {DONE: "checked", CANCELLED: "cancelled"}.get(rank, "Planned")


def fix_item(ws: layout.Workspace, issue: provider.Details) -> str:
    return str(issue.number) if len(ws.repos) == 1 else issue.reference


def render(task: str, title: str, rank: int, status: str) -> str:
    named = f"{task}{' ' + title if title else ''}"
    if rank == CANCELLED:
        return f"- ~~{named}~~: {status}"
    return f"- [{'x' if rank == DONE else ' '}] {named}: {status}"


def put(text: str, task: str, rank: int, status: str, title: str | None = None) -> str:
    """Returns text with the line of task moved forward to rank and status.
    A task without a line gains one where title is given.
    A line only moves forward; a struck line stays."""
    lines, newline = body.lines_of(text)
    found = task_lines(lines)
    held = found.get(task)
    if held is not None:
        if held[2] >= rank:
            return text
        lines[held[0]] = render(task, held[1], rank, status)
        return newline.join(lines)
    if title is None:
        return text
    line = render(task, title, rank, status)
    span = body.section(lines, TASKS)
    if span is None:
        kept = body.trimmed(lines)
        return newline.join(kept + ([""] if kept else []) + [f"## {TASKS}", "", line])
    empty = [
        index
        for index in body.unfenced(lines)
        if span[0] < index < span[1] and body.EMPTY.fullmatch(lines[index].strip())
    ]
    if not found and empty:
        lines[empty[0]] = line
        return newline.join(lines)
    if found:
        last = max(index for index, _, _ in found.values())
        while last + 1 < span[1] and lines[last + 1].strip() and lines[last + 1][:1].isspace():
            last += 1
    else:
        last = max(
            index for index in range(span[0], span[1]) if index == span[0] or lines[index].strip()
        )
    lines[last + 1 : last + 1] = ["", line] if last == span[0] else [line]
    return newline.join(lines)


def moved(text: str, moves: Iterable[tuple[str, int, str, str | None]]) -> tuple[str, list[str]]:
    """Returns (text with its task lines moved forward, the changes made)."""
    changes = []
    for task, rank, status, title in moves:
        changed = put(text, task, rank, status, title)
        if changed != text:
            changes.append(f"task {task}: {status}")
            text = changed
    return text, changes


def write(
    session: provider.Session,
    issue: provider.Details,
    moves: list[tuple[str, int, str, str | None]],
) -> None:
    """Moves issue's task lines forward and prints each change."""
    edit = items.Edit(None, moved, moves)
    if session.edit_body(issue.repo, issue.number, edit):
        for change in edit.result[0]:
            print(f"{issue.reference} {change}")
        sys.stdout.flush()


def served(ws: layout.Workspace, repo: str) -> tuple[provider.GitHub | None, str]:
    """Returns (the provider serving the origin of ws's repo, owner/repo), or (None, "")."""
    host, own = provider.provider(config.origin(ws.repos[repo]))
    return host, own or ""


def app_bot(session: provider.Session) -> str:
    """The login of the agents' bot; only for a session whose app() holds."""
    assert session.tokens is not None
    return session.tokens.bot()


class Issues:
    """The open issues of repos through session, each repo read once."""

    def __init__(self, session: provider.Session, repos: list[str]) -> None:
        self.session, self.repos, self.listed = session, repos, {}

    def opened(self, repo: str) -> list[provider.Details]:
        if repo not in self.listed:
            self.listed[repo] = self.session.open_issues(repo)
        return self.listed[repo]

    def features(self) -> list[provider.Details]:
        return [
            issue
            for repo in self.repos
            for issue in self.opened(repo)
            if title_branch(issue.title) is not None
            and self.session.trusted(issue.repo, issue.author)
        ]

    def feature(self, branch: str, repo: str) -> provider.Details | None:
        """A feature is one repo's branch, issue and PR; two open issues for one branch refuse."""
        found = [
            issue
            for issue in self.opened(repo)
            if title_branch(issue.title) == branch
            and self.session.trusted(issue.repo, issue.author)
        ]
        if len(found) > 1:
            raise Failure(
                f"{' and '.join(issue.reference for issue in found)} are each titled for {branch}; "
                "close all but one"
            )
        return found[0] if found else None


class Unread(Failure):
    """A feature issue the host leaves unread, or whose repo's origin has no provider.
    host: the host failed, so a rerun may read it."""

    def __init__(self, text: str, reference: str, reason: str, host: bool) -> None:
        super().__init__(text)
        self.reference, self.reason, self.host = reference, reason, host


def issue_branch(ws: layout.Workspace, repo: str, number: int, bare: bool = True) -> str:
    """Returns the branch the title of issue number names; refuses as feature_issue does."""
    return feature_issue(ws, repo, number, bare)[2]


def feature_issue(
    ws: layout.Workspace,
    repo: str,
    number: int,
    bare: bool = True,
    command: str | None = "worktree add",
    closed: bool = False,
    rerun: str | None = None,
) -> tuple[provider.Session, provider.Details, str]:
    """Returns (session, Details, branch) of the open feature issue number of ws's repo.
    Refuses an origin without a provider, an issue the host lacks or leaves unread,
    an item opened by an author outside the core trust level, a PR,
    a closed issue unless closed is set, and a title naming no branch.
    bare: the item was a bare number, which a fix repeats.
    command: the `epc` command a fix names; None for a task's issue.
    rerun: the command a failed read names to run again."""
    host, own = served(ws, repo)
    if host is None:
        reason = f"the origin of {repo} is on a host epc has no provider for"
        raise Unread(
            f"{reason}; "
            + ("run `epc worktree add <branch>`" if command == "worktree add" else NO_PROVIDER),
            f"{repo}#{number}",
            reason,
            host=False,
        )
    try:
        session = provider.session_of(host)
        found = session.details(own, number)
        trusted = session.trusted(own, found.author)
    except provider.HostError as error:
        if error.status == 404:
            if command is None:
                raise Failure(
                    f"{own} holds no issue {number}, which a task's id names; run "
                    "`epc task add <n> --title <title>`"
                ) from None
            raise Failure(
                f"{own} holds no issue {number}: name the feature issue, or run "
                f"`epc {command} <owner>/<repo>#{number}`"
            ) from None
        again = rerun or (
            f"epc {command} {number if bare else f'{own}#{number}'}" if command else None
        )
        raise Unread(
            f"{own}#{number} went unread: {error}; run "
            + (f"`{again}`" if again else "the command")
            + " again once the host answers",
            f"{own}#{number}",
            str(error),
            host=True,
        ) from None
    if not trusted:
        shown = "pr (fork)" if found.fork else found.kind
        raise Failure(
            f"{found.reference} {shown} {found.state} {found.author}: opened by an author outside the core "
            "trust level; epc takes no branch from its title"
        )
    if found.kind != "issue":
        named = membership.feature_named(found)
        if command is None:
            raise Failure(f"{found.reference} is a PR; a task names its feature issue")
        if named is not None:
            item = (
                named[1] if bare and named[0].lower() == own.lower() else f"{named[0]}#{named[1]}"
            )
            raise Failure(f"{found.reference} is a PR; run `epc {command} {item}`")
        fix = f"{found.head}" if bare else f"{found.head} --repo {repo}"
        # epc task add takes no --repo:
        # a qualified item's branch is a fix of `epc worktree add` alone.
        fixable = not found.fork and (bare or command == "worktree add")
        raise Failure(
            f"{found.reference} is a PR; name its feature issue"
            + (f", or run `epc {command} {fix}`" if fixable else "")
        )
    if found.state != "open" and not closed:
        taker = "a feature worktree" if command == "worktree add" else "a task"
        raise Failure(
            f"{found.reference} is closed; {taker} takes an open feature issue: reopen {found.reference}"
        )
    branch = title_branch(found.title)
    if branch is None:
        raise Failure(
            f'the title of {found.reference} names no branch; title it "`<type>/<slug>`: <summary>"'
        )
    return session, found, branch


class Placeholder(str):
    """A word of a printed command the user fills in; finish_command prints it unquoted."""


BRANCH, MESSAGE, SECTIONS = (
    Placeholder("<branch>"),
    Placeholder("<message>"),
    Placeholder("<sections>"),
)


def no_issue(branch: str, repo: str) -> str:
    return f'{branch} has no feature issue in {repo}; open one titled "`{branch}`: <summary>"'


def patch_task(repo: str) -> str:
    return f"{repo}#0.1"


def unread(branch: str, error: Exception, then: str) -> str:
    if isinstance(error, provider.HostError):
        return f"epc: the feature issue of {branch} went unread: {error}; {then}"
    return f"{error}; {then}"


def unwritten(issue: provider.Details, task: str, error: Exception, rerun: str) -> None:
    """Prints the rerun; a refused write prints nothing, as `epc` names it on stderr."""
    if str(error) in agent.REFUSED:
        return
    print(f"{issue.reference}: task {task}'s line went unwritten: {error}; run `{rerun}` again")
    sys.stdout.flush()


def patch_landed(issues: Issues, ws: layout.Workspace, repo: str, branch: str) -> bool:
    """Returns False where the primary checkout, branch or base is absent or unread."""
    primary = layout.path(ws, repo)
    if not (primary / ".git").exists() or not has_ref(primary, f"refs/heads/{branch}"):
        return False
    try:
        base = base_ref(primary, repo, base_branch(issues, None, ws, repo, branch))
        return any(task == patch_task(repo) for task, _, _ in landings(primary, base, branch))
    except (provider.HostError, Failure):
        return False


def landed_patches(
    ws: layout.Workspace, repo: str
) -> tuple[list[str], list[tuple[str, provider.Details]]]:
    """Returns (patch branches with a task commit and no open feature issue,
    (branch, feature issue) of the rest).
    Both are empty for an origin without a provider, a missing primary checkout
    or a host failure."""
    host, own = served(ws, repo)
    primary = layout.path(ws, repo)
    if host is None or not (primary / ".git").exists():
        return [], []
    patches, features = [], []
    try:
        issues = Issues(provider.session_of(host), [own])
        for head in git(
            "for-each-ref", "--format=%(refname:short)", "refs/heads/", cwd=primary
        ).split():
            if head.startswith("task/") or not patch_landed(issues, ws, repo, head):
                continue
            issue = issues.feature(head, own)
            if issue is None:
                patches.append(head)
            else:
                features.append((head, issue))
    except (provider.HostError, Failure):
        return [], []
    return patches, features


def patch_fix(
    ws: layout.Workspace,
    repo: str,
    branch: str | None = None,
    landed: bool | None = None,
    held: bool | None = None,
) -> str:
    """Returns the `run ...` clause that gives the patch's task a feature issue.
    landed and held: whether the task has a task commit and whether a task folder holds it;
    None reads them.
    A host failure reads no PR, so the task counts as unfinished.
    Without branch, `<branch>` stands in."""
    task, add = patch_task(repo), "epc plan add <epic> --pr "
    named = shlex.quote(branch) if branch is not None else "<branch>"
    pull = None
    if branch is not None:
        held = (layout.path(ws, repo, branch, task) / ".git").exists() if held is None else held
        host, own = served(ws, repo)
        try:
            session = provider.session_of(host) if host is not None else None
            if session is not None:
                pull = next(
                    (
                        pull
                        for pull in reversed(session.head_pulls(own, branch))
                        if session.trusted_open(pull) and membership.feature_named(pull) is None
                    ),
                    None,
                )
            if landed is None and not held:
                landed = session is not None and patch_landed(
                    Issues(session, [own]), ws, repo, branch
                )
        except provider.HostError:
            landed = landed or False
    pr = fix_item(ws, pull) if pull is not None else "<pr>"
    if held:
        landing = finish_command(
            task, branch or BRANCH, MESSAGE, sections=None if pull is not None else SECTIONS
        )
        return f"run `{landing}`, then `{add}{pr}`"
    if landed:
        opened = (
            "" if pull is not None or branch is None else f"`{finish_command(task, branch)}`, then "
        )
        return f"run {opened}`{add}{pr}`"
    start = f"run `epc task start {task} {named}`, or `epc plan add <epic> <file>`"
    if branch is None:
        return f"where {task} landed, run `{add}<pr>`; else {start}"
    return start


def check_patch(ws: layout.Workspace, repo: str, branch: str, task: str) -> None:
    """Refuses a patch's task <repo>#0.<k> where branch has a feature issue,
    <repo>#0.1 has a task commit, or the task differs from <repo>#0.1.
    A host failure warns."""
    host, own = served(ws, repo)
    if host is None:
        return
    try:
        issues = Issues(provider.session_of(host), [own])
        issue = issues.feature(branch, own)
    except provider.HostError as error:
        print(unread(branch, error, f"starting {task} unchecked"), flush=True)
        return
    if issue is not None:
        held = [
            named
            for named, (_, _, rank, status) in task_entries(body.lines_of(issue.body)[0]).items()
            if rank in (PLANNED, STARTED)
            and not status.startswith("Blocked by ")
            and of_repo(named, repo)
            and of_issue(issue, named)
        ]
        listed = (
            f"start one of its open tasks, {', '.join(held)}, or add one"
            if held
            else "add its task"
        )
        raise Failure(
            f"{branch} has the feature issue {issue.reference}; {listed}: run "
            f"`epc task add {fix_item(ws, issue)} --title <title>`"
        )
    if patch_landed(issues, ws, repo, branch):
        raise Failure(
            f"{patch_task(repo)} of {branch} landed; for a second task, "
            f"{patch_fix(ws, repo, branch, landed=True, held=False)}"
        )
    if task != patch_task(repo):
        raise Failure(
            f"{branch} has no feature issue in {own}, so its one task is {patch_task(repo)}; "
            f"{patch_fix(ws, repo, branch, landed=False)}"
        )


def start(session: provider.Session, issue: provider.Details, branch: str, task: str) -> None:
    """A host failure warns; Owned (another bot's feature) raises."""
    try:
        write(session, issue, [(task, STARTED, started(branch, task), None)])
    except provider.HostError as error:
        unwritten(issue, task, error, f"epc task start {task}")
    progress(session, issue)


def progress(session: provider.Session, issue: provider.Details) -> None:
    """Fails silently."""
    if not session.advance(issue, "In progress"):
        return
    try:
        found = epic_of(session, issue)
        if found:
            epic.start(session, epic.epic_issue(session, *found), session.sub_issues(*found))
    except (provider.HostError, items.Failure):
        pass


def land(
    ws: layout.Workspace,
    repo: str,
    branch: str,
    task: str,
    commit: str,
    title: str,
    opening: Opening | None,
    rerun: str,
) -> None:
    """A failure warns, naming rerun: the `epc task finish` that redoes the step.
    Owned (another bot's feature) warns with its own message.
    A patch's task has no task line; it opens the patch's PR only, titled by title,
    with the body and epic that opening gives."""
    host, own = served(ws, repo)
    if host is None:
        return
    try:
        session = provider.session_of(host)
        issues = Issues(session, epic.workspace_repos(ws.root, host))
        issue = issues.feature(branch, own)
    except (provider.HostError, Failure) as error:
        print(unread(branch, error, f"run `{rerun}` again"), flush=True)
        return
    if issue is None and task != patch_task(repo):
        print(f"epc: {no_issue(branch, own)}, then run `{rerun}` again")
        return
    if issue is not None:
        try:
            if of_issue(issue, task):
                write(session, issue, [(task, DONE, commit[:12], title)])
            elif not is_patch(task):
                print(skipped(issue, task), flush=True)
        except provider.HostError as error:
            unwritten(issue, task, error, rerun)
        except Owned as error:
            print(f"epc: {error}", flush=True)
    try:
        open_pull(
            issues,
            issue,
            ws,
            repo,
            branch,
            base_branch(issues, issue, ws, repo, branch),
            head=commit,
            title=title,
            opening=opening,
        )
    except Owned as error:
        print(f"epc: {error}", flush=True)
        return
    except (provider.HostError, Failure) as error:
        print(
            f"epc: the PR of {branch} in {own} went unmade: {error}; run `{rerun}` again",
            flush=True,
        )
        return


def merged_base(
    issues: Issues,
    repo: str,
    primary: Path | None,
    branch: str,
    issue: provider.Details | None,
    seen: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[provider.Details, provider.Details] | None:
    """Returns (the newest merged PR by which base gives way, its feature issue), else None.
    Returns None while a core author's PR of branch is open.
    A PR made before the kit wrote the line counts for an issue open or named by a Base line:
    a PR on a base whose issue closed keeps its base.
    seen: keys of the issues whose chains are being read."""
    session = issues.session
    pulls = session.head_pulls(repo, branch)
    if any(map(session.trusted_open, pulls)):
        return None
    default = default_of(issues, repo, primary)
    for pull in reversed(pulls):
        if pull.state != "merged":
            continue
        named = membership.feature_named(pull)
        if named is not None and named[0].lower() != repo.lower():
            continue
        found = issue if issue is not None else named_feature(session, named, branch)
        if found is None:
            continue

        def chain() -> tuple[()] | Iterator[str]:
            return () if found.key in seen else base_chain(issues, found, primary, repo, seen)

        if (named is not None and membership.key(named) == found.key) or (
            named is None
            and pull.created >= found.created
            and (pull.base == default or pull.base in chain())
        ):
            return pull, found
    return None


def named_feature(
    session: provider.Session, named: tuple[str, int] | None, branch: str
) -> provider.Details | None:
    if named is None:
        return None
    try:
        found = session.details(*named)
    except provider.HostError as error:
        if error.status not in epic.GONE:
            raise
        return None
    return (
        found
        if title_branch(found.title) == branch and session.trusted(found.repo, found.author)
        else None
    )


def base_named(
    issues: Issues, issue: provider.Details
) -> tuple[str, provider.Details | None] | None:
    """Returns (the branch the issue's Base line names, its feature issue or None).
    Returns None without a Base line.
    Refuses a named issue of another repo, and a named item that is no feature issue."""
    lines = body.lines_of(issue.body)[0]
    for index in body.unfenced(lines):
        match = BASE_LINE.fullmatch(lines[index])
        if not match:
            continue
        ref = membership.reference(match.group(1), issue.repo)
        if ref is None:
            branch = match.group(1).strip("`")
            return branch, issues.feature(branch, issue.repo)
        if ref[0].lower() != issue.repo.lower():
            raise Failure(
                f"the Base line of {issue.reference} names {match.group(1)}, an issue of another repo; "
                f"name a branch or an issue of {issue.repo}"
            )
        found = issues.session.details(*ref)
        branch = title_branch(found.title)
        if (
            found.kind != "issue"
            or branch is None
            or not issues.session.trusted(found.repo, found.author)
        ):
            raise Failure(
                f"the Base line of {issue.reference} names {found.reference}, no feature issue"
            )
        return branch, found
    return None


def owner(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """Returns None for no issue, no Owner line or an origin without a provider.
    Raises provider.HostError for a host failure, Failure for two issues."""
    host, own = served(ws, repo)
    if host is None:
        return None
    issue = Issues(provider.session_of(host), [own]).feature(branch, own)
    return None if issue is None else owner_of(issue.body)


def owner_of(text: str) -> str | None:
    lines = body.lines_of(text)[0]
    return next(
        (
            match.group(1)
            for match in (OWNER_LINE.fullmatch(lines[index]) for index in body.unfenced(lines))
            if match
        ),
        None,
    )


def other_owner(session: provider.Session, text: str) -> str | None:
    """Raises provider.HostError where the agents' bot goes unread."""
    held = owner_of(text)
    if held is None or not session.app():
        return None
    return held if held.lower() != app_bot(session).lower() else None


def with_owner(text: str, login: str) -> str:
    """Replaces an Owner line text holds, else adds it as with_line does.
    A closing newline stays."""
    lines, newline = body.lines_of(text)
    line = f"- Owner: `{login}`"
    held = next(
        (index for index in body.unfenced(lines) if OWNER_LINE.fullmatch(lines[index])), None
    )
    if held is not None:
        lines[held] = line
        return newline.join(lines)
    out = with_line(text, OWNER_LINE, line)
    return out + newline if text.endswith(newline) and not out.endswith(newline) else out


def with_base(text: str, line: str) -> str:
    lines, newline = body.lines_of(text)
    free = body.unfenced(lines)
    held = next((index for index in free if OWNER_LINE.fullmatch(lines[index])), None)
    if held is None or any(BASE_LINE.fullmatch(lines[index]) for index in free):
        return with_line(text, BASE_LINE, line)
    lines.insert(held, line)
    return newline.join(lines)


def owned_elsewhere(held: str, branch: str) -> str:
    return (
        f"{branch} is owned by {held}, its feature issue's Owner line says; leave the branch, or at the "
        f"user's word run `epc worktree add {shlex.quote(branch)} --take`"
    )


class Owned(items.Failure):
    """Refuses a write to a body another bot owns (owned_body)."""


def owned_after(failed: Iterable[str]) -> None:
    """Prints each of failed as an `epc:` line before Owned stops a command,
    so the refusal stands alone."""
    for failure in failed:
        print(f"epc: {failure}", flush=True)


def owned_body(session: provider.Session, item: provider.Details) -> str | None:
    """Returns None unless, with the agents' app, another bot owns the body of item:
    a feature issue whose Owner line names it, or a PR whose Closes or Feature line
    by a core author names one."""
    if not session.app():
        return None
    if item.kind == "pr":
        feature = pull_feature(session, item)
        if feature is None:
            return None
        item = feature
    branch = title_branch(item.title)
    held = other_owner(session, item.body) if branch else None
    return owned_elsewhere(held, branch) if held and branch else None


def pull_feature(session: provider.Session, pull: provider.Details) -> provider.Details | None:
    named = membership.feature_named(pull)
    if named is None:
        return None
    try:
        found = session.details(*named)
    except provider.HostError as error:
        if error.status not in epic.GONE:
            raise
        return None
    if (
        found.kind != "issue"
        or title_branch(found.title) is None
        or not session.trusted(found.repo, found.author)
    ):
        return None
    return found


def default_of(issues: Issues, repo: str, primary: Path | None) -> str:
    return issues.session.default_branch(repo) or (
        default_base(primary, repo)[0] if primary else ""
    )


def held_base(primary: Path, branch: str | None) -> str | None:
    run = subprocess.run(
        ["git", "config", "--get", f"branch.{branch}.{config.BASE_KEY}"],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    return run.stdout.strip() or None if run.returncode == 0 else None


def base_chain(
    issues: Issues,
    issue: provider.Details | None,
    primary: Path | None,
    repo: str,
    seen: Collection[tuple[str, int]] = frozenset(),
    branch: str | None = None,
) -> Iterator[str]:
    """Each base is the one its Base line names, else the one the branch holds in primary,
    else the default branch (default_of);
    then, while a base's feature merged, that feature's base."""
    seen, current = set(seen) | ({issue.key} if issue else set()), issue
    while True:
        named = base_named(issues, current) if current else None
        if named is None:
            held = (
                held_base(primary, title_branch(current.title) if current else branch)
                if primary
                else None
            )
            default = default_of(issues, repo, primary)
            if held is None or held == default:
                yield default
                return
            named = held, issues.feature(held, repo)
        yield named[0]
        merged = merged_base(issues, repo, primary, *named, frozenset(seen))
        if merged is None or merged[1].key in seen:
            return
        seen.add(merged[1].key)
        current = merged[1]


def base_branch(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    branch: str | None = None,
) -> str:
    """The base branch of issue's feature, or of the patch branch for issue None."""
    primary = layout.path(ws, repo)
    primary = primary if (primary / ".git").exists() else None
    return list(base_chain(issues, issue, primary, served(ws, repo)[1], branch=branch))[-1]


def feature_base(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """The base branch of branch, a branch without a feature issue read as a patch is by
    base_branch: its held base, down the chain of merged features;
    None where no host serves repo."""
    host, own = served(ws, repo)
    if host is None:
        return None
    return base_branch(Issues(provider.session_of(host), [own]), None, ws, repo, branch)


def with_line(text: str, pattern: re.Pattern[str], line: str, first: bool = False) -> str:
    """Puts line after the list opening text, or where first ahead of that list,
    else ahead of the text.
    Text already holding a line the pattern matches stays unchanged."""
    lines, newline = body.lines_of(text)
    scanned = [0] if first else body.unfenced(lines)
    if any(pattern.fullmatch(lines[index]) for index in scanned):
        return text
    if lines and TOP_ITEM.match(lines[0]):
        end = (
            0
            if first
            else next(
                (index for index, held in enumerate(lines) if not TOP_ITEM.match(held)), len(lines)
            )
        )
        return newline.join(lines[:end] + [line] + lines[end:])
    kept = body.trimmed(lines)
    return newline.join([line] + ([""] + kept if kept else []))


def epic_line(session: provider.Session, repo: str, epic: tuple[str, int] | None) -> list[str]:
    """Returns [] for no epic, and for a private epic of a public repo."""
    if epic is None:
        return []
    if epic[0].lower() == repo.lower():
        return [f"- Epic: #{epic[1]}"]
    if session.public(repo) and not session.public(epic[0]):
        return []
    return [f"- Epic: {epic[0]}#{epic[1]}"]


class Based:
    """The feature's base and owner for `epc worktree add <branch>`, read before the worktrees.
    bases: repo -> the base its issue's Base line gives; a differing base is refused.
    owners, with the agents' app: repo -> (login its Owner line names or None, the agents' bot).
    A host failure warns; Owned (another bot's feature) raises."""

    def __init__(
        self,
        ws: layout.Workspace,
        repos: Iterable[str],
        branch: str,
        base: str | None,
        take: bool = False,
    ) -> None:
        self.ws, self.branch, self.take = ws, branch, take
        self.bases, self.found, self.owners, self.unread, sessions = {}, {}, {}, {}, {}
        for repo in repos:
            host, own = served(ws, repo)
            if host is None:
                continue
            try:
                if host not in sessions:
                    sessions[host] = provider.session_of(host)
                issues = Issues(sessions[host], [own])
                issue = issues.feature(branch, own)
                if issue is None:
                    continue
                named = base_named(issues, issue) is not None
                if named:
                    self.bases[repo] = base_branch(issues, issue, ws, repo)
                if issues.session.app():
                    self.owners[repo] = (
                        owner_of(issue.body),
                        app_bot(issues.session),
                    )
            except provider.HostError as error:
                owned = (
                    f"; its Owner line went unread and unwritten: run `{self.rerun(repo)}` again"
                    if not take and agent.has_app(ws.root)
                    else ""
                )
                print(unread(branch, error, f"its base stays local{owned}"), flush=True)
                self.bases.pop(repo, None)
                self.unread[repo] = error
                continue
            self.found[repo] = issues, issue, named

    def rerun(self, repo: str) -> str:
        named = ["--repo", repo] if len(self.ws.repos) > 1 else []
        return shlex.join(
            ["epc", "worktree", "add", self.branch, *named, *(["--take"] if self.take else [])]
        )

    def refusal(self, repo: str, base: str | None) -> str | None:
        found = self.bases.get(repo)
        if found is not None and found != base:
            return f"the base of {self.found[repo][1].reference} is {found}; pass --base {found}"
        return None

    def other(self, repo: str) -> str | None:
        held, bot = self.owners.get(repo, (None, None))
        return held if held is not None and held.lower() != bot.lower() else None

    def write(self, repo: str, base: str) -> None:
        """A host failure warns; without take, another bot's feature raises Owned."""
        if repo not in self.found or self.found[repo][2]:
            return
        issues, issue, _ = self.found[repo]
        try:
            try:
                found = issues.feature(base, issue.repo)
            except Failure:
                found = None
            text = f"#{found.number}" if found else f"`{base}`"
            line = f"- Base: {text}"
            if issues.session.edit_body(
                issue.repo, issue.number, lambda held: with_base(held, line), claim=self.take
            ):
                print(f"{issue.reference} Base: {text}", flush=True)
        except provider.HostError as error:
            print(
                f"{issue.reference}: its Base line went unwritten: {error}; add - Base: `{base}`",
                flush=True,
            )

    def own(self, repo: str) -> list[str]:
        """Returns the failures: with take, an Owner line naming another bot after the write,
        an issue unread or a write failed; else a failed write warns,
        and another bot's line raises Owned."""
        take, rerun = self.take, self.rerun(repo)
        if take and repo in self.unread and agent.has_app(self.ws.root):
            return [
                f"the Owner line of {self.branch} in {repo} went unwritten: {self.unread[repo]}; run `{rerun}` again"
            ]
        if repo not in self.owners:
            return []
        issues, issue, _ = self.found[repo]
        session, bot = issues.session, self.owners[repo][1]
        seen = []

        def edit(held: str) -> str:
            seen[:] = [owner_of(held)]
            return with_owner(held, bot) if take or seen[0] is None else held

        try:
            if session.edit_body(issue.repo, issue.number, edit, claim=True) and (
                take or seen[0] is None
            ):
                print(f"{issue.reference} Owner: {bot}", flush=True)
            if not take:
                if seen and seen[0] is not None and seen[0].lower() != bot.lower():
                    raise Owned(owned_elsewhere(seen[0], self.branch))
                return []
            held = owner_of(session.details(issue.repo, issue.number).body)
        except provider.HostError as error:
            failed = (
                f"{issue.reference}: its Owner line went unwritten: {error}; run `{rerun}` again"
            )
            if take:
                return [failed]
            print(failed, flush=True)
            return []
        if held is None:
            return [
                f"{issue.reference} holds no Owner line after the take's write; run `{rerun}` again"
            ]
        if held.lower() != bot.lower():
            return [
                f"{held} took {self.branch} after this take's write, the Owner line of {issue.reference} says; "
                f"leave the branch, or at the user's word run `{rerun}` again"
            ]
        return []


def epic_of(session: provider.Session, item: provider.Details) -> tuple[str, int] | None:
    named = []
    if item.milestone:
        milestone = next(
            (
                held
                for held in session.milestones(item.repo, "open")
                if held.title == item.milestone
            ),
            None,
        )
        named = epic.epics_named(milestone.description) if milestone else []
    named = named or epic.pull_epics(session, item)
    return named[0] if named else None


def open_pull(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str,
    head: str,
    title: str | None = None,
    opening: Opening | None = None,
) -> provider.Details | None:
    """Opens the feature's draft PR of branch, head its head commit, into base; prints the PR made.
    Returns None where a PR of the repo belongs to issue, for the patch's PR (membership.patch_pull)
    and for an open PR of branch by an author outside the core trust level, which it names.
    An open patch's PR gains issue's Closes line.
    issue None: a patch's PR, titled by title.
    opening, an Opening, gives its epic and sections.
    The body: `- Closes #<n>`, `- Epic: #<n>` where the issue has an epic, `## Needs attention`."""
    session, own = issues.session, served(ws, repo)[1]
    pulls = session.head_pulls(own, branch)
    lineless = [pull for pull in pulls if membership.feature_named(pull) is None]
    patch = membership.patch_pull(session, lineless, head)
    if patch is not None:
        if issue is not None and patch.state in ("open", "draft"):
            line = f"- Closes #{issue.number}"
            if session.edit_body(
                own,
                patch.number,
                lambda text: with_line(text, membership.CLOSES_LINE, line, first=True),
            ):
                print(f"{patch.reference} Closes #{issue.number}", flush=True)
        return None
    if issue is not None and any(membership.belongs(session, pull, issue) for pull in pulls):
        return None
    held = next(
        (pull for pull in pulls if pull.state in ("open", "draft") and pull.base == base), None
    )
    if held is not None:
        print(
            f"{held.reference} pr {held.state} {held.author}: opened by an author outside the core "
            "trust level; close it to let epc open the feature's PR",
            flush=True,
        )
        return None
    if issue is not None:
        named = epic.FEATURE_TITLE.match(issue.title)
        assert named
        title = issue.title[named.end() :].strip()
    title = f"{branch.partition('/')[0]}: {title}"
    found = epic_of(session, issue) if issue is not None else (opening.epic if opening else None)
    lines = [
        *([f"- Closes #{issue.number}"] if issue is not None else []),
        *epic_line(session, own, found),
    ]
    milestone = next(
        (
            held
            for held in session.milestones(own, "open")
            if found
            and membership.key(found) in map(membership.key, epic.epics_named(held.description))
        ),
        None,
    )
    text = "\n".join(
        [*lines, *([""] if lines else []), f"## {body.NEEDS_ATTENTION}", "", body.EMPTY_NEEDS]
    )
    pull = session.create_pull(
        own,
        branch,
        base,
        title,
        opening.sections(text) if issue is None and opening is not None else text,
    )
    print(
        f"{pull.reference} opened: {'draft ' if pull.state == 'draft' else ''}PR of {branch} into {base}"
    )
    if milestone is not None:
        try:
            session.set_milestone(own, pull.number, milestone.number)
        except provider.HostError as error:
            print(
                f"{pull.reference}: its milestone went unset: {error}; set it to {milestone.title}"
            )
    sys.stdout.flush()
    return pull


class Opening:
    """The body of the PR that a patch's first task commit opens.
    epic: (owner/repo, number) or None, named by its Epic line.
    sections: an items.Sections, written as its sections.
    given: the --epic text or None."""

    def __init__(
        self, epic: tuple[str, int] | None, sections: items.Sections, given: str | None = None
    ) -> None:
        self.epic, self.sections, self.given = epic, sections, given


def ahead(primary: Path, base: str, ref: str) -> bool:
    return git("rev-list", "-1", ref, "--not", base, cwd=primary) != ""


def landings(
    primary: Path, base: str | list[str], branch: str, head: str | None = None
) -> list[tuple[str, str, str]]:
    """Returns (task, commit, summary) of each Task trailer of base..branch, oldest first.
    Follows first parents only: the commits of a merged branch belong to another feature.
    base: a ref, or a list of refs whose commits stay out."""
    bases = [base] if isinstance(base, str) else base
    log = git(
        "log",
        "--reverse",
        "--first-parent",
        "--no-show-signature",
        "--format=%H%x00%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
        head or f"refs/heads/{branch}",
        "--not",
        *bases,
        cwd=primary,
    )
    out = []
    for entry in log.split("\x02"):
        commit, _, rest = entry.strip("\n").partition("\x00")
        tasks, _, subject = rest.partition("\x00")
        out += [
            (task.strip(), commit, summary(subject))
            for task in tasks.split(",")
            if TASK.fullmatch(task.strip())
        ]
    return out


def base_ref(primary: Path, repo: str, branch: str) -> str:
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        if has_ref(primary, ref):
            return ref
    raise Failure(f"the base {branch} names no branch of {repo}, local or of origin")


def settled_base(
    issues: Issues, repo: str, primary: Path | None, branch: str, cache: dict[tuple[str, str], str]
) -> str:
    """Returns the base of a PR into branch: branch itself,
    or, where branch gives way, the base of the PR that merged it.
    cache: (repo, branch) -> answer."""
    key, seen = (repo.lower(), branch), {branch}
    if key not in cache:
        current = branch
        while True:
            found = merged_base(issues, repo, primary, current, issues.feature(current, repo))
            if found is None or found[0].base in seen:
                break
            current = found[0].base
            seen.add(current)
        cache[key] = current
    return cache[key]


def check_bases(issues: Issues, checkouts: dict[str, Path]) -> list[str]:
    """Names each open PR whose base gives way, with its settled base; returns the failures.
    checkouts: lowercase owner/repo -> primary; a repo without one reads from the host only.
    A PR from a fork or by an author outside the core trust level shows its number, kind,
    state and author only."""
    session, failed, cache = issues.session, [], {}
    for repo in issues.repos:
        primary = checkouts.get(repo.lower())
        try:
            pulls = session.open_pulls(repo)
        except provider.HostError as error:
            failed.append(f"the open PRs of {repo} went unread: {error}; run `epc sync` again")
            continue
        for pull in pulls:
            try:
                base = settled_base(issues, repo, primary, pull.base, cache)
            except (provider.HostError, Failure) as error:
                failed.append(
                    f"{pull.reference}: its base went unread: {error}; run `epc sync` again"
                )
                continue
            # A PR whose head is base, as in a sync back, keeps its base.
            if base == pull.base or not pull.fork and pull.head == base:
                continue
            named = (
                f"{pull.reference} {'pr (fork)' if pull.fork else 'pr'} {pull.state} {pull.author}"
                if pull.fork or not session.trusted(repo, pull.author)
                else pull.reference
            )
            print(
                f"{named}: its base {pull.base} merged; run "
                f"`gh pr edit {pull.number} -R {repo} --base {base}`",
                flush=True,
            )
    return failed


def merged(issues: Issues, issue: provider.Details) -> bool:
    """issue: a feature issue, whose title names its branch."""
    session = issues.session
    branch = title_branch(issue.title)
    assert branch is not None
    pulls = [
        pull
        for pull in session.head_pulls(issue.repo, branch)
        if membership.belongs(session, pull, issue)
    ]
    return not any(pull.state in ("open", "draft") for pull in pulls) and any(
        pull.state == "merged" for pull in pulls
    )


def check_open(issues: Issues) -> list[str]:
    """Names each open feature issue whose feature merged and whose Needs attention holds no
    unchecked item; refuses two open issues for one branch in one repo.
    Returns the failures."""
    try:
        found = issues.features()
    except provider.HostError as error:
        return [f"the open feature issues went unread: {error}; run `epc sync` again"]
    failed, titled = [], {}
    for issue in found:
        titled.setdefault((issue.repo, title_branch(issue.title)), []).append(issue)
    for (repo, branch), held in titled.items():
        if len(held) > 1:
            try:
                issues.feature(branch, repo)
            except Failure as error:
                failed.append(f"{error}; run `epc sync` again")
            continue
        issue = held[0]
        try:
            if body.pending(issue.body) or not merged(issues, issue):
                continue
        except provider.HostError as error:
            failed.append(f"{issue.reference}: its PRs went unread: {error}; run `epc sync` again")
            continue
        print(
            f"{issue.reference} is open and its PR merged; run `gh issue close {issue.number} -R {issue.repo}`",
            flush=True,
        )
    return failed


def closed_pull(
    session: provider.Session, repo: str, branch: str, issue: provider.Details | None = None
) -> provider.Details | None:
    pulls = [
        pull
        for pull in session.head_pulls(repo, branch)
        if session.trusted(pull.repo, pull.author)
        and (issue is None or membership.belongs(session, pull, issue))
    ]
    if (
        not pulls
        or pulls[-1].state != "closed"
        or any(pull.state in ("open", "draft") for pull in pulls)
    ):
        return None
    return pulls[-1]


def check_features(
    ws: layout.Workspace,
    session: provider.Session,
    repos: list[str],
    features: Mapping[str, Sequence[str]],
) -> list[str]:
    """Reads each feature of features, {branch: open task folders}, and writes nothing.
    A branch with no issue in the repo is a patch (check_patch_branch).
    Prints each mismatch with its fix, a line opening with its item or branch;
    `epc:` lines report local work.
    repos: owner/repo names."""
    failed, issues = [], Issues(session, repos)
    primaries = {
        repo: layout.path(ws, repo)
        for repo in ws.repos
        if served(ws, repo)[0] is session.host and (layout.path(ws, repo) / ".git").is_dir()
    }
    for branch, tasks in features.items():
        for repo, primary in primaries.items():
            local = has_ref(primary, f"refs/heads/{branch}")
            if not local and not has_ref(primary, f"refs/remotes/origin/{branch}"):
                continue
            own = served(ws, repo)[1]
            try:
                issue = issues.feature(branch, own)
            except (provider.HostError, Failure) as error:
                failed.append(unread(branch, error, "run `epc sync` again").removeprefix("epc: "))
                continue
            repo_tasks = [task for task in tasks if of_repo(task, repo)]
            if issue is None:
                failed += check_patch_branch(issues, ws, repo, branch, repo_tasks, local)
            else:
                failed += check_feature(issues, issue, ws, repo, branch, repo_tasks, local)
    checkouts = {served(ws, repo)[1].lower(): primary for repo, primary in primaries.items()}
    failed += check_bases(issues, checkouts) + check_open(issues)
    # Each step that reads the issues refuses two for one branch; the failure shows once.
    return list(dict.fromkeys(failed))


def of_repo(task: str, repo: str) -> bool:
    match = TASK.fullmatch(task)
    return match is not None and match.group("repo") == repo


def of_issue(issue: provider.Details, task: str) -> bool:
    return layout.task_issue(task) == issue.number


def is_patch(task: str) -> bool:
    """A patch's task gets no line once the issue opens;
    any other task of the patch, or <repo>#0.1 again after its task commit, needs the issue."""
    return layout.task_issue(task) == 0


def skipped(issue: provider.Details, task: str, repo: str | None = None) -> str:
    """repo: the repo of the open task folder, which adds the fix."""
    line = f"{issue.reference}: no line for the task {task}, which names issue #{layout.task_issue(task)}"
    return (
        line
        if repo is None
        else (
            f"{line}; remove its task folder and add the task as "
            f"{repo}#{issue.number}.{next_k(issue, repo)}"
        )
    )


def next_k(issue: provider.Details, repo: str) -> int:
    """Once a patch's issue opens, its next task is <repo>#<n>.1."""
    return next_number(issue.body, repo, issue.number)


def next_number(text: str, repo: str, number: int) -> int:
    """Struck lines count."""
    prefix = f"{repo}#{number}."
    return 1 + max(
        (
            int(task[len(prefix) :])
            for task in task_lines(body.lines_of(text)[0])
            if task.startswith(prefix) and task[len(prefix) :].isdecimal()
        ),
        default=0,
    )


def finish_command(
    task: str,
    branch: str | None = None,
    message: str | None = None,
    sections: str | None = SECTIONS,
    epic: str | None = None,
) -> str:
    patch = TASK.fullmatch(task) is not None and is_patch(task)
    words = [
        *([branch] if branch else []),
        *(["-m", message] if message else []),
        *(["--file", sections] if patch and sections else []),
        *(["--epic", epic] if patch and epic else []),
    ]
    return " ".join(
        [
            "epc task finish",
            task,
            *(word if isinstance(word, Placeholder) else shlex.quote(word) for word in words),
        ]
    )


def check_feature(
    issues: Issues,
    issue: provider.Details,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    tasks: Sequence[str],
    local: bool,
) -> list[str]:
    """Returns the failures.
    tasks: the repo's open task folders; local: whether the repo holds the branch."""
    primary = layout.path(ws, repo)
    try:
        base = base_branch(issues, issue, ws, repo)
        ref = base_ref(primary, repo, base)
        landed = [
            (task, commit)
            for task, commit, _ in (landings(primary, ref, branch) if local else [])
            if of_repo(task, repo)
        ]
    except (provider.HostError, Failure) as error:
        return [f"{issue.reference}: its task lines went unread: {error}; run `epc sync` again"]
    entries = task_entries(body.lines_of(issue.body)[0])
    for task in tasks:
        held = entries.get(task)
        if of_issue(issue, task) and (held is None or held[2] == PLANNED):
            print(
                f"{issue.reference}: task {task} has its task folder and its line reads "
                f"{status_of(*held[2:]) if held else 'nothing'}; run `epc task start {task}`",
                flush=True,
            )
        elif not of_issue(issue, task) and not is_patch(task):
            print(skipped(issue, task, repo), flush=True)
    unchecked = []
    for task, commit in landed:
        held = entries.get(task)
        if of_issue(issue, task) and (held is None or held[2] < DONE):
            unchecked.append((task, commit))
        elif not of_issue(issue, task) and not is_patch(task):
            print(skipped(issue, task), flush=True)
    return check_pull(issues, issue, ws, repo, branch, ref, unchecked) + check_closed(
        issues, issue, ws, repo, branch
    )


def check_patch_branch(
    issues: Issues, ws: layout.Workspace, repo: str, branch: str, tasks: Sequence[str], local: bool
) -> list[str]:
    """tasks: the repo's open task folders; local: whether the repo holds the branch.
    A branch is a patch, its PR read, where its task folders and task commits together
    name the patch's task only.
    A branch holding a task of a numbered issue that is closed or names another branch
    gets an `epc:` line naming each such issue to reopen or retitle,
    then `epc sync`'s kept line to follow.
    A branch holding only a patch's tasks is a mismatch naming the issue to open.
    A branch holding no task gets that line only where the repo holds the branch
    with commits past its base; a branch only origin holds stays silent."""
    primary = layout.path(ws, repo)
    try:
        ref = base_ref(primary, repo, base_branch(issues, None, ws, repo, branch))
        held = set(tasks) | {
            task
            for task, _, _ in (landings(primary, ref, branch) if local else [])
            if of_repo(task, repo)
        }
        if not held and not (local and ahead(primary, ref, f"refs/heads/{branch}")):
            return []
    except (provider.HostError, Failure) as error:
        return [f"the base of {branch} in {repo} went unread: {error}; run `epc sync` again"]
    if held != {patch_task(repo)}:
        own = served(ws, repo)[1]
        numbered = sorted({layout.task_issue(task) for task in held} - {0})
        if numbered:
            print(
                f"epc: {branch} holds tasks of {', '.join(f'{own}#{number}' for number in numbered)}, closed or "
                f"naming another branch; reopen or retitle {'the issue' if len(numbered) == 1 else 'the issues'}, then "
                f"follow its kept line",
                flush=True,
            )
        else:
            print(f"{'' if held else 'epc: '}{no_issue(branch, own)}", flush=True)
        return []
    return check_pull(issues, None, ws, repo, branch, ref) + check_closed(
        issues, None, ws, repo, branch
    )


def check_pull(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str,
    unchecked: Sequence[tuple[str, str]] = (),
) -> list[str]:
    """unchecked: (task, commit) pairs, oldest first.
    The newest unchecked task names both fixes in one line."""
    failed, last = missing_pull(issues, issue, ws, repo, branch, base)
    own = served(ws, repo)[1]
    if last is not None and unchecked:
        last = unchecked[-1][0]
    for task, commit in unchecked:
        assert issue is not None
        missing = f", and {branch} of {own} has no PR" if task == last else ""
        print(
            f"{issue.reference}: task {task} landed as {commit[:12]} and its line is unchecked{missing}; "
            f"run `{finish_command(task, branch)}`",
            flush=True,
        )
    if last is not None and last not in dict(unchecked):
        print(f"{branch} of {own} has no PR; run `{finish_command(last, branch)}`", flush=True)
    return failed


def missing_pull(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str,
) -> tuple[list[str], str | None]:
    """Returns (the failures, the task of the newest task commit the branch origin holds past base,
    where no PR exists, else None).
    Names an open PR of branch by an author outside the core trust level,
    which blocks the PR `epc` opens."""
    session, primary, own = issues.session, layout.path(ws, repo), served(ws, repo)[1]
    ref = f"refs/remotes/origin/{branch}"
    if not has_ref(primary, ref):
        return [], None
    try:
        if not ahead(primary, base, ref):
            return [], None
        pulls = session.head_pulls(own, branch)
        lineless = [pull for pull in pulls if membership.feature_named(pull) is None]
        if membership.patch_pull(
            session, lineless, git("rev-parse", ref, cwd=primary)
        ) is not None or (
            issue is not None and any(membership.belongs(session, pull, issue) for pull in pulls)
        ):
            return [], None
        tasks = [
            task for task, _, _ in landings(primary, base, branch, head=ref) if of_repo(task, repo)
        ]
    except (provider.HostError, Failure) as error:
        return [f"the PRs of {branch} in {own} went unread: {error}; run `epc sync` again"], None
    held = next(
        (
            pull
            for pull in pulls
            if pull.state in ("open", "draft") and not session.trusted_open(pull)
        ),
        None,
    )
    if held is not None:
        print(
            f"{held.reference} pr {held.state} {held.author}: opened by an author outside the core "
            "trust level; close it to let epc open the feature's PR",
            flush=True,
        )
        return [], None
    return [], tasks[-1] if tasks else None


def check_closed(
    issues: Issues, issue: provider.Details | None, ws: layout.Workspace, repo: str, branch: str
) -> list[str]:
    own = served(ws, repo)[1]
    try:
        pull = closed_pull(issues.session, own, branch, issue)
    except provider.HostError as error:
        return [f"the PRs of {branch} in {own} went unread: {error}; run `epc sync` again"]
    if pull is None:
        return []
    item = fix_item(ws, issue) if issue is not None else None
    fixes = (
        f"; or run `epc worktree remove {shlex.quote(branch)}`, then `epc plan move {item} --backlog`; "
        f"or run `epc plan cancel {item} --reason <text>`"
        if issue is not None
        else f", or `epc task cancel {patch_task(repo)} {shlex.quote(branch)} --reason <text>`"
    )
    print(
        f"{pull.reference}, the PR of {branch}, closed unmerged; its worktree {layout.path(ws, repo, branch)}: "
        f"run `gh pr reopen {pull.number} -R {own}`{fixes}",
        flush=True,
    )
    return []
