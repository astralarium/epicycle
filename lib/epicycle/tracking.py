"""The feature issue of a branch in a repo, its task lines, its base and its PR."""

from __future__ import annotations

import re
import shlex
import sys
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING
from typing import NamedTuple

from . import agent
from . import body
from . import config
from . import epic
from . import fields
from . import items
from . import layout
from . import membership
from . import orchestrator
from . import provider
from . import style
from .git import Failure
from .git import branch_config
from .git import default_base
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Iterable
    from collections.abc import Iterator
    from collections.abc import Mapping
    from collections.abc import Sequence
    from pathlib import Path

TASKS = "Tasks"
OPEN = {"open", "draft"}
# (upstream, the fork, a feature's branch) -> its PRs there, or the failure of their read;
# kept for the command, a plan of epc next starting afresh.
SENT: dict[tuple[str, str, str], list[provider.Details] | provider.HostError] = {}
# (repo, a feature's branch) of each upstream PR left unread -> (the line that notes it,
# the failure, the host's time then, None where no later read helps).
UNREAD: dict[tuple[str, str], tuple[str, Exception, str | None]] = {}
# Holds an entry while the caller reports UNREAD itself, so that note_unread prints nothing.
REPORTED: list[bool] = []
TOP_ITEM = re.compile(r"- \S")


def summary(message: str) -> str:
    return message.strip().split("\n", 1)[0].strip()


def title_branch(title: str) -> str | None:
    match = epic.FEATURE_TITLE.match(title)
    return match.group(1) if match else None


def is_feature(issue: provider.Details) -> bool:
    return makes_feature(issue.title, issue.body)


def makes_feature(title: str, text: str) -> bool:
    """Whether an issue of this title and text is a feature: the title names a branch
    or the text has task lines, which stay where the title lost the branch."""
    return title_branch(title) is not None or bool(named_lines(body.lines_of(text)[0]))


def begun(issue: provider.Details) -> bool:
    """Whether a task of the feature issue has started or finished."""
    lines = named_lines(body.lines_of(issue.body)[0]).values()
    # A planned task can be blocked too.
    return any(line.rank in (fields.STARTED, fields.DONE) and not line.blocked for _, line in lines)


def task_lines(lines: list[str], repo: str) -> dict[layout.Task, tuple[int, fields.TaskLine]]:
    """named_lines of an issue of repo, by task."""
    return {layout.Task(repo, name): held for name, held in named_lines(lines).items()}


def listing(lines: list[str]) -> list[tuple[int, str]]:
    """(index, line) of each line under Tasks outside a fence, trailing space dropped."""
    span = body.section(lines, TASKS)
    if span is None:
        return []
    return [(at, lines[at].rstrip()) for at in body.unfenced(lines) if span[0] < at < span[1]]


def unread_lines(lines: list[str], number: int) -> list[str]:
    """The lines that epc cannot read as the tasks they show, in the issue number.
    Under Tasks: each unindented line that is no task line or repeats a task's,
    a fence's opening among them, and each indented one that opens as a task line does.
    Outside it: each line that opens as a task line does
    and names a task of the issue without a line."""
    span = body.section(lines, TASKS)
    named = named_lines(lines)
    shown = {*body.unfenced(lines), *(start for start, _ in body.fences(lines))}
    out = []
    for at in sorted(shown):
        line = lines[at].rstrip()
        opens = fields.OPENS_AS_TASK.match(line)
        if span is None or not span[0] < at < span[1]:
            if opens and opens[1].startswith(f"#{number}.") and opens[1] not in named:
                out.append(line)
        elif line and not body.EMPTY.fullmatch(line):
            if line[:1].isspace():
                unread = opens
            else:
                found = fields.task_line(line)
                unread = not found or named[found.name][0] != at
            if unread:
                out.append(line)
    return out


def open_fence(lines: list[str]) -> str | None:
    """Names what a fence left open hides; None where lines leave none open."""
    if not body.ends_open(lines):
        return None
    opening = lines[body.fences(lines)[-1][0]].strip()
    return f'the text past the fence "{opening}", which is not closed'


def unreadable(lines: list[str], number: int) -> list[str]:
    """Names each thing that the feature issue number shows of a task and epc cannot read."""
    out = [f'the line "{line}"' for line in unread_lines(lines, number)]
    if body.section(lines, TASKS) is None:
        out.append(f"the tasks, as it has no ## {TASKS} section")
    named = named_lines(lines)
    headed = (
        fields.opening_task(lines[index])
        for index in body.unfenced(lines)
        if body.HEADING.match(lines[index])
    )
    out += [
        f"the task of the section of {name}, which has no task line"
        for name in dict.fromkeys(filter(None, headed))
        if name not in named
    ]
    if hidden := open_fence(lines):
        out.append(hidden)
    return out


def line_form(name: str) -> str:
    """The task line to write for name, as a refusal names it."""
    return (
        f'"- [ ] `{name}` <title>: <status>", the status {fields.PLANNED_STATUS}, '
        f"{fields.STARTED_STATUS} or {fields.BLOCKED}<item>; "
        f'"- [x] `{name}` <title>: <commit>"; '
        f'or "- ~~`{name}` <title>~~: {fields.cancelled_status("<reason>")}"'
    )


def unread_fix(lines: list[str], task: layout.Task) -> str | None:
    """Quotes the unread line that names task, with the line to write;
    None without one."""
    name = re.compile(rf"{re.escape(task.name)}(?![0-9])")
    unread = unread_lines(lines, task.number)
    held = next((line for line in unread if name.search(line)), None)
    if held is None:
        return None
    return f'cannot read its line "{held}"; write it under ## {TASKS} as {line_form(task.name)}'


def named_lines(lines: list[str]) -> dict[str, tuple[int, fields.TaskLine]]:
    """Returns name -> (line index, its line); a task's first line counts."""
    out = {}
    for index, line in listing(lines):
        found = fields.task_line(line)
        if found and found.name not in out:
            out[found.name] = index, found
    return out


def fix_item(ws: layout.Workspace, issue: provider.Details) -> str:
    return str(issue.number) if len(ws.repos) == 1 else issue.reference


def put(text: str, task: layout.Task, status: str, title: str | None = None) -> str:
    """Returns text with the line of task moved forward to status.
    A task without a line gains one where title is given.
    A line only moves forward; a struck line stays, but for a commit."""
    lines, newline = body.lines_of(text)
    found = named_lines(lines)
    held = found.get(task.name)
    moved_to = fields.TaskLine(task.name, title or "", status)
    if held is not None:
        index, line = held
        landed = line.rank == fields.CANCELLED and moved_to.rank == fields.DONE
        if line.rank >= moved_to.rank and not landed:
            return text
        lines[index] = fields.TaskLine(task.name, line.title, status).text()
        return newline.join(lines)
    if title is None:
        return text
    line = moved_to.text()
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
        last = max(index for index, _ in found.values())
        while last + 1 < span[1] and lines[last + 1].strip() and lines[last + 1][:1].isspace():
            last += 1
    else:
        last = max(
            index for index in range(span[0], span[1]) if index == span[0] or lines[index].strip()
        )
    lines[last + 1 : last + 1] = ["", line] if last == span[0] else [line]
    return newline.join(lines)


def moved(text: str, moves: Iterable[tuple[layout.Task, str, str | None]]) -> tuple[str, list[str]]:
    """Returns (text with its task lines moved forward, the changes made)."""
    changes = []
    for task, status, title in moves:
        changed = put(text, task, status, title)
        if changed != text:
            changes.append(f"task {task}: {status}")
            text = changed
    return text, changes


def write(
    session: provider.Session,
    issue: provider.Details,
    moves: list[tuple[layout.Task, str, str | None]],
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


def upstream_of(ws: layout.Workspace, repo: str) -> str | None:
    """The owner/repo that ws's entry of repo lists as upstream, to which its features go
    without a PR in origin; None for a repo whose features have a PR there."""
    listed = config.upstream(ws.repos[repo])
    return provider.provider(listed)[1] if listed is not None else None


def sent_branch(branch: str) -> str:
    """The fork's branch that holds what a send of the feature branch pushed."""
    return f"send/{branch}"


def sent_pulls(
    session: provider.Session, ws: layout.Workspace, repo: str, branch: str, needed: bool = False
) -> list[provider.Details] | None:
    """The upstream PRs of the feature branch of ws's repo:
    those from its sent_branch in the fork by a core author of the fork.
    None for an unanswered read, which a note tells, or which raises HostError where needed."""
    upstream, own = upstream_of(ws, repo), served(ws, repo)[1]
    if upstream is None:
        return []
    key = upstream, own, branch
    if key not in SENT:
        try:
            with session.limits_apart():
                SENT[key] = [
                    pull
                    for pull in session.head_pulls(upstream, sent_branch(branch), fork=own)
                    if pull.head_repo.lower() == own.lower() and session.trusted(own, pull.author)
                ]
        except provider.HostError as error:
            why = f"{error}; look for the PR on {session.host.pulls_page(upstream)}"
            SENT[key] = type(error)(why, error.status) if error.lasting else error
    found = SENT[key]
    if isinstance(found, provider.HostError):
        if needed:
            raise found
        note_unread(repo, branch, found, session.now)
        return None
    return found


def read_sent(
    session: provider.Session,
    ws: layout.Workspace,
    repo: str,
    of: str | provider.Details,
    needed: bool = False,
) -> tuple[bool, provider.Details | None]:
    """(whether the host answered, the one of sent_pulls that counts for a feature of ws's repo:
    an open one, else the newest merged one, else the newest closed one).
    of: the feature's branch, or its issue, which leaves out each PR
    that was not open at some time while the issue was.
    needed: as for sent_pulls."""
    branch = of if isinstance(of, str) else title_branch(of.title)
    found = sent_pulls(session, ws, repo, branch, needed) if branch else []
    if found is None:
        return False, None
    if not isinstance(of, str):
        found = [
            pull for pull in found if membership.belongs(session, replace(pull, fork=False), of)
        ]
    ranked = {(pull.state in OPEN, pull.state == "merged", pull.number): pull for pull in found}
    return True, ranked[max(ranked)] if ranked else None


def sent_pull(
    session: provider.Session, ws: layout.Workspace, repo: str, issue: provider.Details
) -> provider.Details | None:
    """The PR that read_sent gives, read again at each call. Raises HostError."""
    SENT.clear()
    return read_sent(session, ws, repo, issue, needed=True)[1]


def note_unread(repo: str, branch: str, error: Exception, now: str | None = None) -> None:
    """Prints once that the upstream PR of branch stays unknown."""
    if (repo, branch) in UNREAD:
        return
    line = f"{repo}: cannot read the upstream PR of {branch}: {error}"
    if not REPORTED:
        print(f"epc: {line}", file=sys.stderr, flush=True)
    UNREAD[repo, branch] = line, error, now


def branch_pulls(
    session: provider.Session, repo: str, of: str | provider.Details, needed: bool = False
) -> list[provider.Details]:
    """The PRs of a branch of repo, owner/repo, oldest first:
    origin's, and that of read_sent, as a PR of the branch
    whose sha is the last commit of the branch sent into it.
    Raises HostError for origin's; of, needed: as for read_sent."""
    from . import history

    branch = of if isinstance(of, str) else str(title_branch(of.title))
    pulls = session.head_pulls(repo, branch)
    place = repo_of(session, repo)
    pull = read_sent(session, *place, of, needed)[1] if place else None
    if place and pull:
        sha = history.sent_commit(*place, branch, pull) or pull.sha
        pulls.append(replace(pull, head=branch, fork=False, sha=sha))
    return sorted(pulls, key=lambda pull: pull.created)


def feature_pulls(
    session: provider.Session, issue: provider.Details, needed: bool = False
) -> list[provider.Details]:
    """The PRs among branch_pulls that belong to the feature issue, oldest first."""
    if epic.feature_head(session, issue) is None:
        return []
    pulls = branch_pulls(session, issue.repo, issue, needed)
    return [pull for pull in pulls if membership.belongs(session, pull, issue)]


def agents_login(session: provider.Session) -> str:
    """The app's bot or the machine account; only for a session whose identified() holds."""
    assert session.tokens is not None
    return session.tokens.login()


def own_name(session: provider.Session) -> str | None:
    """The name of the workspace's orchestrator;
    None before its first claim, outside a workspace and where agents have no identity."""
    if not session.identified():
        return None
    assert session.tokens is not None
    return orchestrator.name(agents_login(session), session.tokens.root)


def claim_name(session: provider.Session) -> str:
    """The name an Owner line takes (orchestrator.claim);
    only for a session of a workspace whose identified() holds."""
    assert session.tokens is not None and session.tokens.root is not None
    return orchestrator.claim(agents_login(session), session.tokens.root)


class Issues:
    """The open issues of repos through session, each repo read once.
    closed: PR key -> the number of the closed issue that closed_issue gives, else None.
    settled: (owner/repo, branch) -> the base that settled_base found for the branch."""

    def __init__(self, session: provider.Session, repos: list[str]) -> None:
        self.session, self.repos, self.listed, self.closed = session, repos, {}, {}
        self.settled: dict[tuple[str, str], str] = {}

    def opened(self, repo: str) -> list[provider.Details]:
        if repo.lower() not in self.listed:
            self.listed[repo.lower()] = self.session.open_issues(repo)
        return self.listed[repo.lower()]

    def features(self, repos: list[str] | None = None) -> list[provider.Details]:
        return [
            issue
            for repo in (self.repos if repos is None else repos)
            for issue in self.opened(repo)
            if epic.feature_head(self.session, issue) is not None
        ]

    def feature(
        self, branch: str, repo: str, named: provider.Details | None = None
    ) -> provider.Details | None:
        """A feature is one repo's branch, issue and PR; two for one branch raise Doubled.
        named: the branch's issue where already read, which the list may lack."""
        found = [named] if named is not None else []
        found += [
            issue
            for issue in self.opened(repo)
            if (named is None or issue.key != named.key)
            and epic.feature_head(self.session, issue) == branch
        ]
        if len(found) > 1:
            raise Doubled(found, branch)
        return found[0] if found else None


class Doubled(Failure):
    """Refuses a branch that two open feature issues name."""

    def __init__(self, issues: list[provider.Details], branch: str) -> None:
        super().__init__(
            f"{' and '.join(issue.reference for issue in issues)} have {branch} in their titles; "
            "cancel all but the one with the work: run `epc plan cancel <n> --reason <text>`"
        )
        self.issues = issues


class NoBranch(Failure):
    """Refuses a base that names no branch of the repo."""


# The refusals of the base a feature names, which another base clears.
BASE_FAULTS = (NoBranch, Doubled)


class Unread(Failure):
    """A feature issue the host leaves unread, or whose repo's origin has no provider.
    host: the host failed, so a rerun may read it.
    error: that failure."""

    def __init__(
        self,
        text: str,
        reference: str,
        reason: str,
        host: bool,
        error: provider.HostError | None = None,
    ) -> None:
        super().__init__(text)
        self.reference, self.reason, self.host, self.error = reference, reason, host, error


def feature_issue(
    ws: layout.Workspace,
    repo: str,
    number: int,
    bare: bool = True,
    command: str | None = "feature start",
    rerun: str | None = None,
    naming: Callable[[str], str] | None = None,
) -> tuple[provider.Session, provider.Details, str]:
    """Returns (session, Details, branch) of the feature issue number of ws's repo, open or closed.
    Refuses an origin without a provider, an issue the host lacks or leaves unread,
    an item opened by an author outside the core trust level, a PR and a title naming no branch.
    bare: the item was a bare number, which a fix repeats.
    command: the `epc` command a fix names; None for a task's issue.
    rerun: the command a failed read names to run again.
    naming: item -> the command a fix names; None gives `epc <command> <item>`."""
    naming = naming or (lambda item: f"epc {command} {item}")
    host, own = served(ws, repo)
    if host is None:
        reason = f"the origin of {repo} is not on GitHub"
        raise Unread(
            f"{reason}; run `{naming(BRANCH)}`" if command == "feature start" else reason,
            f"{repo}#{number}",
            reason,
            host=False,
        )
    try:
        session = provider.session_of(host, ws.root)
        found = session.details(own, number)
        trusted = session.trusted(own, found.author)
        feature, lacked = None, ""
        if trusted and found.kind == "pr" and command is not None:
            issues = Issues(session, [own])
            feature = pull_feature(session, found, issues)
            if feature is None:
                lacked = no_feature(issues, found, naming(Placeholder("<issue>")))
    except provider.HostError as error:
        if error.status == provider.TRANSFERRED:
            fix = "name the feature issue" if command else "run `epc sync`"
            raise Failure(f"{error}; {fix}") from None
        if error.status in epic.GONE:
            if command is None:
                raise Failure(
                    f"{own} has no issue {number}, which the task id names; run "
                    "`epc task add <issue> --title <title>`"
                ) from None
            fix = naming(Placeholder(f"<owner>/<repo>#{number}"))
            raise Failure(
                f"{own} has no issue {number}; name the feature issue, or run `{fix}`"
            ) from None
        again = rerun or (
            f"epc {command} {number if bare else f'{own}#{number}'}" if command else None
        )
        raise Unread(
            f"cannot read {own}#{number}: {error}; run "
            + (f"`{again}`" if again else "the command")
            + " again",
            f"{own}#{number}",
            str(error),
            host=True,
            error=error,
        ) from None
    if not trusted:
        shown = "pr (fork)" if found.fork else found.kind
        raise Failure(
            f"{found.reference} {shown} {found.state} {found.author}: opened by an author outside the core "
            "trust level; epc takes no branch from its title"
        )
    if found.kind != "issue":
        if command is None:
            raise Failure(f"{found.reference} is a PR; a task belongs to a feature issue")
        if feature is None:
            raise Failure(f"{found.reference} {lacked}")
        item = str(feature.number) if bare else feature.reference
        raise Failure(f"{found.reference} is a PR; run `{naming(item)}`")
    branch = title_branch(found.title)
    if branch is None:
        raise Failure(unnamed(session, found))
    return session, found, branch


def unnamed(session: provider.Session, issue: provider.Details) -> str:
    """The refusal of an issue whose title names no branch."""
    if issue.subs:
        return f"{issue.reference} is an epic; name one of its features"
    return (
        f"{issue.reference} is not a feature issue; name one, or if it is meant as a feature, "
        f"{retitle_step(session, issue)}, the type {epic.TYPES}"
    )


class Placeholder(str):
    """A word of a printed command the user fills in; finish_command prints it unquoted."""


BRANCH, MESSAGE = Placeholder("<branch>"), Placeholder("<message>")


class Titled(NamedTuple):
    """What `epc feature start` opens the feature issue of a branch with."""

    title: str
    epic: str | None = None
    file: str | None = None

    def flags(self) -> list[str]:
        given = ("--title", self.title), ("--epic", self.epic), ("--file", self.file)
        return [word for flag, value in given if value is not None for word in (flag, value)]


UNTITLED = Titled(Placeholder("<title>"))


def quoted(words: Iterable[str]) -> str:
    return " ".join(word if isinstance(word, Placeholder) else shlex.quote(word) for word in words)


def then_rerun(error: object, rerun: str) -> str:
    """error and the run of rerun, in order after a step that error names."""
    join = ", then" if "run `" in str(error) else ";"
    return f"{error}{join} run `{rerun}` again"


def failed_read(
    what: str, error: object, rerun: str, going: str | None = None, left: str = ""
) -> None:
    """For a read that a command's check needs: refuses, naming rerun.
    going: the words for what continues anyway; prints a note then, but for empty words.
    left: what of the task or feature stays unchecked, which the note names."""
    if going is None:
        raise Failure(then_rerun(f"cannot read {what}: {error}", rerun)) from None
    if not going:
        return
    print(f"epc: cannot read {what}: {error}; {going}, its {left} unchecked", flush=True)


def unread(branch: str, error: Exception, rerun: str) -> str:
    if isinstance(error, provider.HostError):
        return then_rerun(f"cannot read the feature issue of {branch}: {error}", rerun)
    return then_rerun(error, rerun)


def unwritten(issue: provider.Details, task: str, error: Exception, rerun: str) -> str:
    return then_rerun(f"{issue.reference}: cannot write the line of task {task}: {error}", rerun)


def start(session: provider.Session, issue: provider.Details, task: layout.Task) -> None:
    """A host failure warns; Owned (another orchestrator's feature) raises."""
    try:
        write(session, issue, [(task, fields.STARTED_STATUS, None)])
    except provider.HostError as error:
        # `epc` names a refused write on stderr at its end.
        if error not in agent.REFUSED:
            style.say_rerun(unwritten(issue, task, error, f"epc task start {task}"))
    session.advance(issue, "In progress")


def finish(
    ws: layout.Workspace,
    repo: str,
    branch: str,
    task: layout.Task,
    commit: str,
    title: str,
    rerun: str,
) -> list[str]:
    """Writes the task's line and opens the feature's PR.
    Returns the failure of each step not done, naming rerun, the `epc task finish` that redoes it;
    that of another orchestrator's feature (Owned) keeps its own message."""
    host, own = served(ws, repo)
    if host is None:
        return []
    try:
        session = provider.session_of(host, ws.root)
        issues = Issues(session, epic.workspace_repos(ws.root, host))
        issue = issues.feature(branch, own)
        fix = issue_fix(issues, own, branch) if issue is None else None
    except (provider.HostError, Failure) as error:
        return [unread(branch, error, rerun)]
    if issue is None:
        return [f"{branch} has no open feature issue; {fix}, then run `{rerun}` again"]
    failed: list[str] = []
    try:
        if task.number == issue.number:
            write(session, issue, [(task, commit[:12], title)])
        else:
            print(skipped(issue, task), flush=True)
    except provider.HostError as error:
        failed.append(unwritten(issue, task, error, rerun))
    except Owned as error:
        return [str(error)]
    into = ""
    try:
        base = base_branch(issues, issue, ws, repo, branch)
        into = f" into {base}"
        open_pull(issues, issue, ws, repo, branch, base)
    except Owned as error:
        failed.append(str(error))
    except (provider.HostError, Failure) as error:
        what = f"cannot open the PR of {branch}{into} in {own}: {error}"
        failed.append(then_rerun(what, rerun))
    return failed


def merged_base(issues: Issues, repo: str, branch: str, primary: Path | None = None) -> str | None:
    """The base of the newest PR of branch by a core author, to which branch, a base, gives way
    once that PR merged and none is open; else None.
    A branch still on the host gives way only as a `<type>/<slug>` with no commit past that PR:
    a lasting branch, such as develop or docs, goes on.
    So does a reused name: one with an open feature issue the PR does not belong to,
    or whose branch in primary has commits past the PR."""
    session = issues.session
    pulls = [
        pull for pull in branch_pulls(session, repo, branch) if session.trusted(repo, pull.author)
    ]
    if not pulls or pulls[-1].state != "merged" or {pull.state for pull in pulls} & OPEN:
        return None
    sha, local = pulls[-1].sha, f"refs/heads/{branch}"
    issue = issues.feature(branch, repo)
    if issue is not None and not membership.belongs(session, pulls[-1], issue):
        return None
    # A checkout that lacks the PR's head is behind it.
    if primary and has_ref(primary, local) and has_commit(primary, sha):
        if not is_ancestor(primary, local, sha):
            return None
    head = session.branch_head(repo, branch)
    kind, slash, _ = branch.partition("/")
    ended = bool(slash) and kind in epic.BRANCH_TYPES and head == sha
    if head is not None and not ended:
        return None
    sent = pulls[-1].repo.lower() != repo.lower()
    return default_of(issues, repo, primary) if sent else pulls[-1].base


def settling(
    issues: Issues,
    repo: str,
    branch: str,
    primary: Path | None = None,
    skip: str | None = None,
    last: str = "",
) -> Iterator[str]:
    """branch, then each base it and its followers give way to (merged_base).
    skip: the branch whose base this is, which never becomes its own; last: a base that stays."""
    current, seen = branch, {skip}
    while True:
        yield current
        seen.add(current)
        onto = None if current == last else merged_base(issues, repo, current, primary)
        if onto is None or onto in seen:
            return
        current = onto


def base_named(
    issues: Issues, issue: provider.Details
) -> tuple[str, provider.Details | None] | None:
    """Returns (the branch the issue's Base line names, its feature issue or None).
    Returns None without a Base line.
    Raises NoBranch for an issue of another repo, one the host lacks and an item that is no
    feature issue."""
    lines = body.lines_of(issue.body)[0]
    for index in body.preamble(lines):
        written = fields.base_in(lines[index])
        if written is None:
            continue
        ref = membership.reference(written, issue.repo)
        if ref is None:
            return written, issues.feature(written, issue.repo)
        if ref[0].lower() != issue.repo.lower():
            raise NoBranch(
                f"the Base line of {issue.reference} names {written}, an issue of another repo; "
                f"name a branch or an issue of {issue.repo}"
            )
        try:
            found = issues.session.details(*ref)
        except provider.HostError as error:
            if error.status not in epic.GONE:
                raise
            why = (
                f", but {error}"
                if error.status == provider.TRANSFERRED
                else ", which does not exist"
            )
            raise NoBranch(f"the Base line of {issue.reference} names {written}{why}") from None
        branch = title_branch(found.title)
        if (
            found.kind != "issue"
            or branch is None
            or not issues.session.trusted(found.repo, found.author)
        ):
            raise NoBranch(
                f"the Base line of {issue.reference} names {found.reference}, which is not a feature issue"
            )
        return branch, found
    return None


def read_feature(issues: Issues, branch: str, repo: str) -> provider.Details | None:
    """The open feature issue of branch, read by its number:
    the list of issues, which lags behind an edit, gives the number alone."""
    listed = issues.feature(branch, repo)
    if listed is None:
        return None
    try:
        found = issues.session.details(listed.repo, listed.number)
    except provider.HostError as error:
        if error.status not in epic.GONE:
            raise
        return None
    return found if found.state == "open" and title_branch(found.title) == branch else None


def owned_branch(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """owned_body of the feature issue of branch;
    None too for no issue and for an origin without a provider.
    Raises provider.HostError for a host failure, Failure for two issues."""
    host, own = served(ws, repo)
    if host is None:
        return None
    session = provider.session_of(host, ws.root)
    if session.identified():
        agents_login(session)  # read and kept now, so that the issue is the last request here
    issue = read_feature(Issues(session, [own]), branch, own)
    return None if issue is None else owned_body(session, issue)


def owner_of(text: str) -> str | None:
    lines = body.lines_of(text)[0]
    found = (fields.owner_in(lines[index]) for index in body.preamble(lines))
    return next((held for held in found if held is not None), None)


def other_owner(session: provider.Session, text: str) -> str | None:
    """Raises provider.HostError where the agents' login goes unread."""
    held = owner_of(text)
    if held is None or not session.identified():
        return None
    return None if orchestrator.same(held, own_name(session)) else held


def with_owner(text: str, name: str) -> str:
    """Replaces an Owner line text holds, else adds it as with_line does.
    A closing newline stays."""
    lines, newline = body.lines_of(text)
    line = fields.owner_line(name)
    held = next(
        (index for index in body.preamble(lines) if fields.OWNER.fullmatch(lines[index])), None
    )
    if held is not None:
        lines[held] = line
        return newline.join(lines)
    out = with_line(text, fields.OWNER, line)
    return out + newline if text.endswith(newline) and not out.endswith(newline) else out


def without_owner(text: str) -> str:
    lines, newline = body.lines_of(text)
    held = {index for index in body.preamble(lines) if fields.OWNER.fullmatch(lines[index])}
    return newline.join(line for index, line in enumerate(lines) if index not in held)


def with_base(text: str, line: str) -> str:
    lines, newline = body.lines_of(text)
    head = body.preamble(lines)
    held = next((index for index in head if fields.OWNER.fullmatch(lines[index])), None)
    if held is None or any(fields.BASE.fullmatch(lines[index]) for index in head):
        return with_line(text, fields.BASE, line)
    lines.insert(held, line)
    return newline.join(lines)


def add_command(
    ws: layout.Workspace,
    repo: str,
    branch: str,
    take: bool = False,
    base: str | None = None,
    peers: str | None = None,
    titled: Titled | None = None,
) -> str:
    """repo may be several, comma-separated.
    branch may be an item; `<owner>/<repo>#<n>` names its repo, so it takes no --repo.
    titled: for a branch without a feature issue, what its issue opens with."""
    placed = re.fullmatch(r"[^/]+/[^/]+#\d+", branch)
    flags = [
        *(["--repo", repo] if len(ws.repos) > 1 and not placed else []),
        *(["--base", base] if base is not None else []),
        *(["--peers", peers] if peers is not None else []),
        *(titled.flags() if titled is not None else []),
    ]
    return quoted(["epc", "feature", "take" if take else "start", branch, *flags])


def repo_of(session: provider.Session, repo: str) -> tuple[layout.Workspace, str] | None:
    """(the session's workspace, its name for owner/repo); None where it lists no such repo."""
    if session.tokens is None or session.tokens.root is None:
        return None
    ws = config.load_workspace(session.tokens.root)
    return next(
        ((ws, name) for name in ws.repos if served(ws, name)[1].lower() == repo.lower()), None
    )


def goes_upstream(session: provider.Session, repo: str) -> bool:
    """Whether a feature of owner/repo goes to an upstream, without a PR in repo."""
    held = repo_of(session, repo)
    return held is not None and upstream_of(*held) is not None


def owned_elsewhere(held: str, branch: str, ws: layout.Workspace, repo: str) -> str:
    return (
        f"{branch} is owned by {held}; leave the branch, "
        f"or if the user asks, run `{add_command(ws, repo, branch, take=True)}`"
    )


def owned_issue(session: provider.Session, held: str, branch: str, issue: provider.Details) -> str:
    """owned_elsewhere for a command that may run outside a workspace of issue's repo,
    where no take can run."""
    found = repo_of(session, issue.repo)
    if found is not None:
        return owned_elsewhere(held, branch, *found)
    return (
        f"{branch} is owned by {held}, and this folder is not "
        f"in a workspace that lists {issue.repo}; run the command in the workspace that owns the feature"
    )


class Owned(items.Failure):
    """Refuses a write to a body another orchestrator owns (owned_body)."""


def owned_after(failed: Iterable[str]) -> None:
    """Prints each of failed as an `epc:` line before Owned stops a command,
    so the refusal stands alone."""
    for failure in failed:
        print(f"epc: {failure}", flush=True)


def owned_body(
    session: provider.Session,
    item: provider.Details,
    issues: Issues | None = None,
) -> str | None:
    """Returns None unless, where agents have an identity,
    another orchestrator owns the body of item:
    a feature issue whose Owner line names it, or a PR of such an issue, open or closed.
    issues: as for pull_feature."""
    if not session.identified():
        return None
    if item.kind == "pr":
        issues = issues or Issues(session, [item.repo])
        pull = item if item.head else session.pull(item.repo, item.number)
        found = ((other_owner(session, issue.body), issue) for issue in guards(issues, pull))
        return next(
            (owned_issue(session, held, pull.head, issue) for held, issue in found if held), None
        )
    if not is_feature(item):
        return None
    held = other_owner(session, item.body)
    if held is None:
        return None
    if branch := title_branch(item.title):
        return owned_issue(session, held, branch, item)
    return (
        f"{item.reference} is owned by {held}, and its title does not name a branch; "
        "leave the issue, "
        "or if the user asks, ask them to start its title with `<type>/<slug>`:, "
        "then run `epc feature take <type>/<slug>`"
    )


def corrects(issue: provider.Details, written: str | None = None) -> bool:
    """Whether a change of the text of issue, to the body written where that changes too,
    corrects a closed issue, which asks for no owner: one that keeps its Owner line."""
    kept = written is None or owner_of(written) == owner_of(issue.body)
    return issue.kind == "issue" and issue.state == "closed" and kept


def check_owner(
    session: provider.Session, item: provider.Details, issues: Issues | None = None
) -> None:
    refusal = owned_body(session, item, issues)
    if refusal:
        raise Owned(refusal)


def guards(issues: Issues, pull: provider.Details) -> list[provider.Details]:
    """The issues whose Owner lines guard pull: its feature issue (pull_feature),
    else each of two open ones, else those that may hold its work (work_issues),
    for an ended PR its closed one alone."""
    session = issues.session
    pull = pull if pull.head else session.pull(pull.repo, pull.number)
    if held := pull_feature(session, pull, issues):
        return [held]
    if not membership.ours(session, pull):
        return []
    try:
        issues.feature(pull.head, pull.repo)
    except Doubled as error:
        return [session.details(issue.repo, issue.number) for issue in error.issues]
    if pull.state in ("open", "draft"):
        return work_issues(issues, pull.repo, pull.head, pull)
    held = closed_issue(issues, pull)
    return [held] if held else []


def tasks_here(ws: layout.Workspace, repo: str, branch: str) -> list[layout.Task]:
    """The tasks of branch whose folders hold a checkout of ws's repo."""
    return [
        task
        for folder in layout.subfolders(layout.task_home(ws, branch))
        if (task := layout.folder_task(folder.name))
        and task.repo == repo
        and (folder / repo / ".git").exists()
    ]


def committed_tasks(
    issues: Issues, ws: layout.Workspace, repo: str, branch: str
) -> list[layout.Task]:
    """The tasks that the trailers of the own commits of branch name (own_commits);
    none for a branch whose base goes unread, and without the primary checkout."""
    primary = layout.path(ws, repo)
    if not (primary / ".git").exists():
        return []
    heads = (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
    try:
        head = next((ref for ref in heads if has_ref(primary, ref)), None)
        if head is None:
            return []
        base = base_ref(primary, repo, base_branch(issues, None, ws, repo, branch))
        return [task for task, _, _ in own_commits(issues, None, ws, repo, base, branch, head)]
    except Failure:
        return []


def work_issues(
    issues: Issues, repo: str, branch: str, pull: provider.Details | None
) -> list[provider.Details]:
    """The issues that may hold the work of branch of repo, owner/repo, which no open issue names;
    the first holds it, and the Owner line of each guards the branch.
    The one that the branch's task folders here name, closed or under another title, stands alone;
    else those that its commits' trailers name, whose titles name no other branch,
    then the closed one of pull, the branch's open PR.
    The error for a transferred one names the commands that give branch another."""
    session, place = issues.session, repo_of(issues.session, repo)

    def item(number: int) -> provider.Details | None:
        try:
            return session.item(repo, number)
        except provider.HostError as error:
            if error.status != provider.TRANSFERRED:
                raise
            assert place
            start = add_command(*place, branch)
            # Without the repo in a heading, plan add takes that of the folder it runs in.
            heading = (
                f", its task sections headed `## {repo}#N.<k>`" if len(place[0].repos) > 1 else ""
            )
            fix = (
                "run `epc plan add --backlog <file>`, <file> in the form that "
                f"`epc plan add -h` gives{heading}, then `{start}`"
            )
            text = f"{error}; if the feature is yours, {fix}"
            raise provider.HostError(text, error.status) from None

    def named(tasks: Iterable[layout.Task]) -> list[provider.Details]:
        """The issues of tasks by a core author, the one that holds the work first."""
        read = map(item, {task.number for task in tasks})
        found = [
            issue
            for issue in read
            if issue and issue.kind == "issue" and session.trusted(repo, issue.author)
        ]
        return sorted(found, key=work_rank, reverse=True)

    if place and (found := named(tasks_here(*place, branch))):
        return found[:1]
    found = [
        issue
        for issue in (named(committed_tasks(issues, *place, branch)) if place else [])
        if title_branch(issue.title) in (None, branch)
    ]
    # Anyone's commit can hold a trailer: it never hides the PR's own issue from the owner check.
    closed = closed_issue(issues, pull) if pull else None
    return found + ([closed] if closed else [])


def work_rank(issue: provider.Details) -> tuple[bool, bool, str, int]:
    """Orders the issues that may hold a branch's work; the highest holds it."""
    return not issue.dropped, issue.state == "open", issue.closed, issue.number


def closed_issue(issues: Issues, pull: provider.Details) -> provider.Details | None:
    """The closed issue that pull, a PR without an open one, belongs to: of several, the one
    closed last, one closed as not planned or as a duplicate only where all are."""
    session = issues.session
    if pull.key not in issues.closed:
        # An issue closed while pull was open changed after pull opened.
        found = [
            issue
            for issue, _ in session.stamped(pull.repo, pull.created)[0]
            if issue.kind == "issue" and epic.claims(session, issue, [pull])
        ]
        issues.closed[pull.key] = max(found, key=work_rank).number if found else None
    number = issues.closed[pull.key]
    return session.details(pull.repo, number) if number is not None else None


def pull_feature(
    session: provider.Session, pull: provider.Details, issues: Issues | None = None
) -> provider.Details | None:
    """The feature issue of pull: the one open issue whose title names the PR's branch,
    read again at each call.
    None too for two such issues, a PR from a fork
    or one by an author outside the core trust level.
    issues: the command's one reading of the open issues; None reads them here."""
    pull = pull if pull.head else session.pull(pull.repo, pull.number)
    if not membership.ours(session, pull):
        return None
    try:
        issue = read_feature(issues or Issues(session, [pull.repo]), pull.head, pull.repo)
    except Doubled:
        return None
    return issue if issue and membership.belongs(session, pull, issue) else None


def no_feature(issues: Issues, pull: provider.Details, again: str) -> str:
    """Why pull has no feature issue (pull_feature), with the fix; the text follows pull's name.
    again: the command that takes the issue in place of an ended PR."""
    if pull.state not in ("open", "draft"):
        return f"is {pull.state}; name its feature issue: run `{again}`"
    if not membership.ours(issues.session, pull):
        return (
            "is from a fork or by an author outside the core trust level; "
            f"open its PR from a branch of {pull.repo}"
        )
    try:
        issues.feature(pull.head, pull.repo)
    except Doubled as error:
        return f"has more than one feature issue: {error}"
    return f"has no open feature issue; {issue_fix(issues, pull.repo, pull.head, pull)}"


def open_head(session: provider.Session, repo: str, branch: str) -> provider.Details | None:
    """The newest open PR of branch by a core author."""
    pulls = session.head_pulls(repo, branch, "open")
    return next(filter(session.trusted_open, reversed(pulls)), None)


def retitle_command(issue: provider.Details, branch: str = "<type>/<slug>") -> str:
    """<old> stays a placeholder: epc repeats no title that someone wrote on the host."""
    title = shlex.quote(f"`{branch}`: <summary>")
    return f"epc issue edit {issue.reference} --title <old> {title}"


def retitle_step(
    session: provider.Session, issue: provider.Details, branch: str = "<type>/<slug>"
) -> str:
    """The step that makes the title of issue name branch: the edit,
    or, for a feature of another orchestrator, which the edit refuses, the user's."""
    if corrects(issue) or owned_body(session, issue) is None:
        return f"run `{retitle_command(issue, branch)}`"
    return f"ask the user to start the title of {issue.reference} with `{branch}`:"


def work_fix(session: provider.Session, issue: provider.Details, branch: str) -> str:
    """The step that makes issue, one of work_issues, the open feature issue of branch."""
    if issue.state == "open":
        return retitle_step(session, issue, branch)
    return f"run `{state_command(issue, 'open')}`"


def in_turn(steps: Sequence[str]) -> str:
    """steps as one instruction; a command that follows another leaves out its `run`."""
    rest = (
        step.removeprefix("run ") if before.startswith("run ") else step
        for before, step in zip(steps, steps[1:])
    )
    return ", then ".join([steps[0], *rest])


def issue_fix(issues: Issues, repo: str, branch: str, pull: provider.Details | None = None) -> str:
    """The step that gives branch of repo, owner/repo, its open feature issue:
    work_fix of the issue that holds its work,
    else the start, or the take of a branch only origin holds.
    pull: the open PR of branch; None looks for one.
    Refuses a branch whose PR merged (worktree.check_going_on)."""
    from . import worktree

    session, held = issues.session, repo_of(issues.session, repo)
    pull = pull or open_head(session, repo, branch)
    if work := work_issues(issues, repo, branch, pull):
        if held:
            worktree.check_going_on(*held, (session, work[0], branch))
        return work_fix(session, work[0], branch)
    if held is None:
        return f"run `{quoted(['epc', 'feature', 'take', branch, *UNTITLED.flags()])}`"
    primary = layout.path(*held)
    away = pull is not None or has_ref(primary, f"refs/remotes/origin/{branch}")
    take = away and not (layout.path(*held, branch) / ".git").exists()
    return f"run `{add_command(*held, branch, take=take, titled=UNTITLED)}`"


def default_of(issues: Issues, repo: str, primary: Path | None) -> str:
    return issues.session.default_branch(repo) or (
        default_base(primary, repo)[0] if primary else ""
    )


def held_base(primary: Path, branch: str | None) -> str | None:
    return (branch_config(primary, branch, config.BASE_KEY) or None) if branch else None


def hold_base(primary: Path, branch: str, base: str) -> None:
    """Records base as the base of branch in primary, which the checks of the branch read."""
    git("config", f"branch.{branch}.{config.BASE_KEY}", base, cwd=primary)


def base_chain(
    issues: Issues,
    issue: provider.Details | None,
    primary: Path | None,
    repo: str,
    branch: str | None = None,
) -> Iterator[str]:
    """The base the issue's Base line names, else the one the branch holds in primary,
    else the default branch (default_of); then each base that base gives way to (settling)."""
    named = base_named(issues, issue) if issue else None
    head, default = (
        title_branch(issue.title) if issue else branch,
        default_of(issues, repo, primary),
    )
    held = named[0] if named else held_base(primary, head) if primary else None
    return settling(issues, repo, held or default, primary, head, default)


def base_branch(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    branch: str | None = None,
) -> str:
    """The base branch of issue's feature, or of branch for issue None."""
    primary = layout.path(ws, repo)
    primary = primary if (primary / ".git").exists() else None
    return list(base_chain(issues, issue, primary, served(ws, repo)[1], branch=branch))[-1]


def follow_base(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    local: bool,
    failed: list[str],
) -> str:
    """The base branch of branch, whose feature issue is issue, or None without one,
    as base_branch gives it.
    Where a base the branch names has merged, also writes that answer into the config
    of the branch, where local, and over the issue's Base line; failed gets an unwritten line."""
    primary, own = layout.path(ws, repo), served(ws, repo)[1]
    chain = list(base_chain(issues, issue, primary, own, branch))
    held = held_base(primary, branch) if local else None
    if chain[0] == chain[-1] and held in (None, chain[-1]):
        return chain[-1]
    session = issues.session
    if issue is not None:
        # The list issue came from may lag behind an edit or a take.
        issue = session.details(issue.repo, issue.number)
        chain = list(base_chain(issues, issue, primary, own, branch))
        if owned_body(session, issue) is not None:
            return chain[-1]
    old, new = chain[0], chain[-1]
    moved, source = local and held != new, old
    if moved and old == new:
        # The config alone may name a merged base.
        held_chain = list(base_chain(issues, None, primary, own, branch))
        source, moved = held_chain[0], held_chain[-1] == new
    # The config first: the next run finds the move by the Base line.
    if moved:
        hold_base(primary, branch, new)
    lines = body.lines_of(issue.body)[0] if issue is not None else []
    found = (fields.base_in(lines[index]) for index in body.preamble(lines))
    written = next((value for value in found if value is not None), None)
    if issue is not None and old != new and written is not None:
        line = base_line(issues, issue.repo, new)
        edit = partial(rebased, written=written, line=line)
        try:
            moved = session.edit_body(issue.repo, issue.number, edit) or moved
        except provider.HostError as error:
            failed.append(
                f"{issue.reference}: cannot update its Base line, which names the merged base {old}: "
                f"{error}; run `epc sync` again"
            )
            return new
    if moved:
        item = issue.reference if issue is not None else own
        print(f"epc: {item}: moved {branch} from its merged base {source} to {new}")
    return new


def base_line(issues: Issues, repo: str, base: str) -> str:
    """The Base line for the branch base of repo, which names its feature issue where it has one."""
    feature = issues.feature(base, repo)
    return fields.base_line(feature.number if feature else base)


def set_base(text: str, line: str) -> str:
    """text with line as its Base line, over the one it has."""
    lines, newline = body.lines_of(text)
    for index in body.preamble(lines):
        if fields.BASE.fullmatch(lines[index]):
            lines[index] = line
            return newline.join(lines)
    return with_base(text, line)


def rebased(text: str, written: str, line: str) -> str:
    """text with line over its Base line, where that still names written."""
    lines, newline = body.lines_of(text)
    for index in body.preamble(lines):
        if fields.base_in(lines[index]) == written:
            lines[index] = line
            break
    return newline.join(lines)


def feature_base(ws: layout.Workspace, repo: str, branch: str) -> str | None:
    """The base branch of branch, a branch without a feature issue, by
    base_branch: its held base, down the chain of merged PRs;
    None where no host serves repo."""
    host, own = served(ws, repo)
    if host is None:
        return None
    return base_branch(Issues(provider.session_of(host, ws.root), [own]), None, ws, repo, branch)


def with_line(text: str, pattern: re.Pattern[str], line: str) -> str:
    """Puts line after the list opening text, else ahead of the text.
    Text already holding a line the pattern matches, ahead of its first heading, stays unchanged."""
    lines, newline = body.lines_of(text)
    if any(pattern.fullmatch(lines[index]) for index in body.preamble(lines)):
        return text
    if lines and TOP_ITEM.match(lines[0]):
        end = next(
            (index for index, held in enumerate(lines) if not TOP_ITEM.match(held)), len(lines)
        )
        return newline.join(lines[:end] + [line] + lines[end:])
    kept = body.trimmed(lines)
    return newline.join([line] + ([""] + kept if kept else []))


class Based:
    """The feature's base and owner for `epc feature start <branch>`, read before the worktrees.
    named: the session and feature issue of the one repo, where the command names an item.
    rerun: the command a refusal says to run again.
    titled: what the issue of a branch without one opens with, else None;
    an issue with another title is refused.
    lacking: repo -> its Issues, where the branch has no feature issue;
    a repo with its issues off is refused.
    work: repo of lacking -> the issue that holds the branch's work (work_issues), where one does.
    bases: repo -> the base its issue's Base line gives; a differing base is refused.
    others: repo -> the other orchestrator its Owner line, or one of work_issues, names.
    mine: the repos whose Owner line names this workspace's orchestrator.
    A host failure refuses."""

    def __init__(
        self,
        ws: layout.Workspace,
        repos: Iterable[str],
        branch: str,
        rerun: str,
        take: bool = False,
        named: tuple[provider.Session, provider.Details] | None = None,
        titled: Titled | None = None,
    ) -> None:
        from . import worktree

        self.titled, self.lacking, self.work = titled, {}, {}
        self.ws, self.branch, self.rerun, self.take = ws, branch, rerun, take
        self.bases, self.found, self.others, self.mine, sessions = {}, {}, {}, set(), {}
        for repo in repos:
            host, own = served(ws, repo)
            if host is None:
                if titled is not None:
                    raise Failure(f"the origin of {repo} is not on GitHub; drop --title")
                continue
            try:
                if named is not None:
                    session, issue = named
                    issues = Issues(session, [own])
                    issues.feature(branch, own, issue)
                else:
                    if host not in sessions:
                        sessions[host] = provider.session_of(host, ws.root)
                    issues = Issues(sessions[host], [own])
                    issue = read_feature(issues, branch, own)
                if issue is None:
                    if issues.session.repo(own).get("has_issues") is False:
                        raise Failure(
                            f"{own} has issues turned off; ask the user to run "
                            f"`gh repo edit {own} --enable-issues`, then run `{rerun}` again"
                        )
                    self.lacking[repo] = issues
                    pull = open_head(issues.session, own, branch)
                    work = work_issues(issues, own, branch, pull)
                    if work:
                        read = issues.session, work[0], branch
                        worktree.check_going_on(ws, repo, read, rerun=rerun)
                        self.work[repo] = work[0]
                    owners = (other_owner(issues.session, issue.body) for issue in work)
                    held = next(filter(None, owners), None)
                    if held is not None:
                        self.others[repo] = held
                    continue
                if titled is not None and issue.title != f"`{branch}`: {titled.title}":
                    start = add_command(ws, repo, fix_item(ws, issue), take)
                    raise Failure(
                        f"{branch} has the feature issue {issue.reference}, {issue.title!r}; "
                        f"run `{start}`"
                    )
                based = base_named(issues, issue) is not None
                if based:
                    self.bases[repo] = base_branch(issues, issue, ws, repo)
                held = other_owner(issues.session, issue.body)
                if held is not None:
                    self.others[repo] = held
                elif orchestrator.same(owner_of(issue.body), own_name(issues.session)):
                    self.mine.add(repo)
            except provider.HostError as error:
                again = "" if error.status == provider.TRANSFERRED else f"; run `{rerun}` again"
                raise Failure(
                    f"cannot read the feature issue of {branch} in {repo}: {error}{again}"
                ) from None
            self.found[repo] = issues, issue, based

    def opening(self, repo: str) -> Titled | None:
        """What a command for the branch in repo opens its issue with; None where it has one,
        open or in work, and where the origin has no provider."""
        lacks = repo in self.lacking and repo not in self.work
        return (self.titled or UNTITLED) if lacks else None

    def taking(self, repo: str) -> str:
        """The steps that take the branch in repo, after the fix of its issue in work."""
        work = self.work.get(repo)
        titled = self.opening(repo)
        take = f"run `{add_command(self.ws, repo, self.branch, take=True, titled=titled)}`"
        if work is None:
            return take
        return in_turn([work_fix(self.lacking[repo].session, work, self.branch), take])

    def base_line(self, issues: Issues, repo: str, base: str) -> str:
        """base_line, naming the branch where its issue cannot be read."""
        try:
            return base_line(issues, repo, base)
        except (Failure, provider.HostError):
            return fields.base_line(base)

    def refusal(self, repo: str, base: str | None) -> str | None:
        found = self.bases.get(repo)
        if found is not None and found != base:
            return f"the base of {self.found[repo][1].reference} is {found}; pass --base {found}"
        return None

    def claim(self, repo: str, base: str | None) -> None:
        """Writes the Base line, where base is given and the issue holds none,
        and where agents have an identity the Owner line, where it holds none or with take.
        Then refuses unless the Owner line names this orchestrator.
        Without an identity a host failure warns."""
        if repo not in self.found:
            return
        issues, issue, based = self.found[repo]
        session, line = issues.session, None
        identified = session.identified()
        if base is not None and not based:
            line = self.base_line(issues, issue.repo, base)
        if line is None and not identified:
            return
        before, claimed = [], []

        def edit(text: str) -> str:
            before[:] = [owner_of(text)]
            claimed[:] = [identified and (self.take or not other_owner(session, text))]
            if identified and not claimed[0]:
                return text
            if line is not None:
                text = with_base(text, line)
            return with_owner(text, claim_name(session)) if identified else text

        try:
            wrote = session.edit_body(issue.repo, issue.number, edit, claim=True)
            held = (
                owner_of(session.details(issue.repo, issue.number).body)
                if identified and wrote
                else before[0]
            )
        except provider.HostError as error:
            if identified:
                raise Failure(
                    f"{issue.reference}: cannot write its Owner line or read it back: {error}; "
                    f"run `{self.rerun}` again"
                ) from None
            print(
                f"{issue.reference}: cannot write its Base line: {error}; add the line `{line}` to it",
                flush=True,
            )
            return
        if identified and held is None:
            raise Failure(
                f"{issue.reference} has no Owner line after writing it; run `{self.rerun}` again"
            )
        if identified and held is not None and not orchestrator.same(held, own_name(session)):
            if claimed[0] and not self.take:
                take = add_command(self.ws, repo, self.branch, take=True)
                raise Failure(
                    f"the Owner line of {issue.reference} names {held} after this command wrote it; "
                    f"run `{self.rerun}` again; if that is refused, leave the branch, "
                    f"or if the user asks, run `{take}`"
                )
            # A rerun covers a late write of the owner this take replaced.
            if claimed[0] and orchestrator.same(held, before[0]):
                raise Failure(
                    f"the Owner line of {issue.reference} names {held} after this command wrote it; "
                    f"run `{self.rerun}` again"
                )
            raise Failure(owned_elsewhere(held, self.branch, self.ws, repo))
        if wrote and line is not None:
            print(f"{issue.reference} {line[2:]}", flush=True)
        if wrote and identified and not orchestrator.same(before[0], held):
            print(f"{issue.reference} Owner: {held}", flush=True)


def epic_of(session: provider.Session, item: provider.Details) -> provider.Details | None:
    """The epic of an issue: its parent, whoever wrote it.
    None for a parent that is a feature or that the host does not show."""
    try:
        found = session.item(*item.parent) if item.parent else None
    except provider.HostError as error:
        if not error.lasting:
            raise
        return None
    return None if found is None or title_branch(found.title) else found


def short(repo: str, number: int, where: str) -> str:
    """Returns #<n> where repo is where, else owner/repo#<n>."""
    return f"#{number}" if repo == where else f"{repo}#{number}"


def outsider_pull(pull: provider.Details) -> str:
    """What holds up the feature's PR where an outsider has one open for its branch."""
    return (
        f"{pull.reference} pr {pull.state} {pull.author}: opened by an author outside the core "
        "trust level; ask the user to close it, so that epc can open the feature's PR"
    )


def open_pull(
    issues: Issues,
    issue: provider.Details,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str,
) -> provider.Details | None:
    """Opens the feature's draft PR of branch into base; prints the PR made.
    Returns None where a PR of the repo belongs to issue,
    and in a repo with an upstream (upstream_of), where it names epc feature ready.
    The body: `- Closes #<n>`.
    Refuses an open PR of branch into base by an author outside the core trust level."""
    if upstream_of(ws, repo):
        print(
            f"{issue.reference}: {branch} goes upstream without a PR here; "
            f"once it is done, run `epc feature ready {shlex.quote(branch)}`",
            flush=True,
        )
        return None
    session, own = issues.session, served(ws, repo)[1]
    pulls = session.head_pulls(own, branch)
    if any(membership.belongs(session, pull, issue) for pull in pulls):
        return None
    held = next(
        (pull for pull in pulls if pull.state in ("open", "draft") and pull.base == base), None
    )
    if held is not None:
        raise Failure(outsider_pull(held))
    named = epic.FEATURE_TITLE.match(issue.title)
    assert named
    title = issue.title[named.end() :].strip()
    pull = session.create_pull(own, branch, base, title, fields.closes_line(issue.number))
    print(
        f"{pull.reference} opened: {'draft ' if pull.state == 'draft' else ''}PR of {branch} into {base}"
    )
    sys.stdout.flush()
    return pull


def ahead(primary: Path, base: str, ref: str) -> bool:
    return git("rev-list", "-1", ref, "--not", base, cwd=primary) != ""


def task_log(
    primary: Path, repo: str, *args: str, env: dict[str, str] | None = None
) -> list[tuple[str, list[str], list[layout.Task], str]]:
    """The commits of repo that git log lists for args, each (commit, parents, tasks, subject).
    tasks: those its Task: trailers name."""
    log = git(
        "log",
        "--format=%H%x00%P%x00%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
        *args,
        cwd=primary,
        env=env,
    )
    out = []
    for entry in filter(None, (entry.strip("\n") for entry in log.split("\x02"))):
        commit, parents, trailers, subject = entry.split("\x00", 3)
        tasks = [
            layout.Task(repo, name)
            for value in trailers.split(",")
            if re.fullmatch(fields.NAME, name := value.strip())
        ]
        out.append((commit, parents.split(), tasks, subject))
    return out


def task_commits(
    ws: layout.Workspace,
    repo: str,
    base: str | list[str],
    branch: str,
    head: str | None = None,
    task: layout.Task | None = None,
) -> list[tuple[layout.Task, str, str]]:
    """Returns (task, commit, summary) of each Task trailer of base..branch, oldest first,
    task's alone where given.
    Follows first parents only: the commits of a merged branch belong to another feature.
    A merged PR's commits count as base's. Raises HostError and Failure.
    base: a ref, or a list of refs whose commits stay out."""
    from . import history

    primary = layout.path(ws, repo)
    tip = head or f"refs/heads/{branch}"
    bases = [base] if isinstance(base, str) else base

    def read(env: dict[str, str]) -> list[tuple[layout.Task, str, str]]:
        log = task_log(primary, repo, "--reverse", "--first-parent", tip, "--not", *bases, env=env)
        return [
            (named, commit, summary(subject))
            for commit, _, tasks, subject in log
            for named in tasks
            if task in (None, named)
        ]

    found = read({})
    # Read where they could take a commit out: one task alone is its own by its name.
    shared = found and task is None
    known = history.grafts(ws, repo, tip, *bases) if shared else []
    if not known:
        return found
    with history.replacing(primary, known) as env:
        return read(env)


def own_commits(
    issues: Issues,
    issue: provider.Details | None,
    ws: layout.Workspace,
    repo: str,
    base: str,
    branch: str,
    head: str | None = None,
) -> list[tuple[layout.Task, str, str]]:
    """task_commits of branch, whose feature issue is issue,
    without the tasks of another branch's merged feature:
    after a squash or a rebase into base, branch still holds the commits it was stacked on."""
    found = task_commits(ws, repo, base, branch, head)
    others = {task.number for task, _, _ in found} - {issue.number if issue else 0}
    own = served(ws, repo)[1]
    merged = {number for number in others if merged_elsewhere(issues, own, branch, number)}
    return [held for held in found if held[0].number not in merged]


def merged_elsewhere(issues: Issues, repo: str, branch: str, number: int) -> bool:
    """Whether issue number is the feature issue of a branch other than branch, whose PR merged."""
    try:
        found = issues.session.details(repo, number)
    except provider.HostError as error:
        if error.status not in epic.GONE:
            raise
        return False
    head = title_branch(found.title)
    if head in (None, branch) or not issues.session.trusted(found.repo, found.author):
        return False
    return merged_pull(issues.session, found) is not None


def base_ref(primary: Path, repo: str, branch: str) -> str:
    held = f"refs/remotes/{branch}" if branch.startswith(f"{config.UPSTREAM}/") else ""
    for ref in filter(None, (held, f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")):
        if has_ref(primary, ref):
            return ref
    raise Failure(f"the base {branch} does not name a branch of {repo}, local or of origin")


def base_command(session: provider.Session, pull: provider.Details, base: str) -> str:
    """The step that sets the base of the open PR pull,
    or of a feature that goes upstream, which feature.change gives as its issue."""
    if pull.kind == "issue":
        edit = f"`epc issue edit {pull.reference} --old <file> --new <file>`"
        return f"run {edit} to make its Base line name {base}"
    if not membership.ours(session, pull):
        return base_step(session, pull, base)
    command = f"`epc pr edit {pull.reference} --base {shlex.quote(base)}`"
    if pull.state == "open":
        return f"run `epc pr draft {pull.reference}`, then {command}"
    return f"run {command}"


def base_step(session: provider.Session, pull: provider.Details, base: str) -> str:
    """The user's step where epc cannot set the base of pull."""
    page = session.host.pull_page(pull.repo, pull.number)
    return f"ask the user to change its base to {base} on {page}"


def state_command(item: provider.Details, state: str) -> str:
    """The command that closes or reopens the issue or PR item: state is closed or open."""
    option = "--close" if state == "closed" else "--reopen"
    return f"epc {item.kind} edit {item.reference} {option}"


def write_base(
    session: provider.Session, pull: provider.Details, base: str, done: str, again: bool = False
) -> None:
    """Sets the base of pull and prints done; where the host refuses,
    prints its reason and the next step instead.
    again: pull has base already, so that its page has nothing to change."""
    try:
        session.change(pull, base=base)
    except provider.HostError as error:
        # The line names a refused write; the exit status stays sync's.
        if error in agent.REFUSED:
            agent.REFUSED.remove(error)
        step = "run `epc sync` again" if again else base_step(session, pull, base)
        word = " again" if again else ""
        print(
            f"{pull.reference}: {session.host.name} did not set the base {base}{word}: "
            f"{error}; {step}",
            flush=True,
        )
        return
    print(done, flush=True)


def taken(issues: Issues, pull: provider.Details) -> bool:
    """Whether an issue that guards pull has another Owner line than this workspace's,
    which has none without the agents' login."""
    own = own_name(issues.session)
    owners = (owner_of(issue.body) for issue in guards(issues, pull))
    return any(held is not None and not orchestrator.same(held, own) for held in owners)


def settled_base(issues: Issues, pull: provider.Details) -> str | None:
    """The base for pull where its own gives way (settling); else None."""
    session, repo, key = issues.session, pull.repo, (pull.repo, pull.base)
    if key not in issues.settled:
        place = repo_of(session, repo)
        primary = layout.path(*place) if place else None
        if primary and not (primary / ".git").is_dir():
            primary = None
        issues.settled[key] = [
            *settling(issues, repo, pull.base, primary, last=session.default_branch(repo))
        ][-1]
    base = issues.settled[key]
    # A PR whose head is base, as in a sync back, keeps its base.
    return None if base == pull.base or not pull.fork and pull.head == base else base


def moves_base(issues: Issues, pull: provider.Details) -> bool:
    """Whether check_bases sets the base of pull."""
    try:
        return (
            membership.ours(issues.session, pull)
            and settled_base(issues, pull) is not None
            and not taken(issues, pull)
        )
    except Doubled:
        return False


def check_bases(issues: Issues, elsewhere: Collection[tuple[str, str]] = ()) -> list[str]:
    """Sets the settled base of each open PR whose base gives way; returns the failures.
    A PR from a fork or by an author outside the core trust level keeps its base:
    its line shows its number, kind, state and author only, and the user's step.
    One of another orchestrator keeps its base without a line.
    elsewhere: the (owner/repo, branch) of each feature whose PR to leave out."""
    session, failed = issues.session, []
    for repo in issues.repos:
        try:
            pulls = session.open_pulls(repo)
        except provider.HostError as error:
            failed.append(f"cannot read the open PRs of {repo}: {error}; run `epc sync` again")
            continue
        for pull in pulls:
            if not pull.fork and (repo, pull.head) in elsewhere:
                continue
            try:
                base = settled_base(issues, pull)
            except (provider.HostError, Failure) as error:
                failed.append(
                    f"{pull.reference}: cannot read its base: {error}; run `epc sync` again"
                )
                continue
            if base is None:
                continue
            try:
                ours = membership.ours(session, pull)
            except provider.HostError as error:
                failed.append(
                    f"{pull.reference}: cannot read the permission of {pull.author}: {error}; "
                    "run `epc sync` again"
                )
                continue
            if not ours:
                kind = "pr (fork)" if pull.fork else "pr"
                print(
                    f"{pull.reference} {kind} {pull.state} {pull.author}: "
                    f"its base {pull.base} merged; {base_step(session, pull, base)}",
                    flush=True,
                )
                continue
            try:
                if taken(issues, pull):
                    continue
            except (provider.HostError, Failure) as error:
                failed.append(
                    f"{pull.reference}: cannot read its owner: {error}; run `epc sync` again"
                )
                continue
            done = f"epc: set the base of {pull.reference} to {base}"
            write_base(session, pull, base, done)
    return failed


def merged_pull(
    session: provider.Session,
    issue: provider.Details | None,
    repo: str = "",
    branch: str = "",
    needed: bool = False,
) -> provider.Details | None:
    """The last merged PR of issue's feature; None without one or while one is open.
    repo and branch: those to read without an issue. needed: as for read_sent."""
    pulls = (
        feature_pulls(session, issue, needed)
        if issue
        else [
            pull
            for pull in branch_pulls(session, repo, branch, needed)
            if not pull.fork and session.trusted(repo, pull.author)
        ]
    )
    pulls = [pull for pull in pulls if pull.state != "closed" and branch in ("", pull.head)]
    return pulls[-1] if pulls and all(pull.state == "merged" for pull in pulls) else None


def merged_work(
    issues: Issues, issue: provider.Details | None, repo: str, branch: str
) -> tuple[provider.Details | None, provider.Details | None]:
    """(the last merged PR of the feature of branch, its issue).
    issue: the open one that names branch; for None, the first of work_issues.
    Without either, the PR goes by name alone and may be an earlier feature's."""
    pull = merged_pull(issues.session, issue, repo, branch)
    if pull and issue is None and (work := work_issues(issues, repo, branch, None)):
        issue = work[0]
        pull = merged_pull(issues.session, issue, repo, branch)
    return pull, issue


def unanswered(session: provider.Session, issue: provider.Details) -> list[str]:
    """The open items under Needs attention of issue that only an answer can check.
    On a feature that goes upstream, the merge of its PR there answers the item Send."""
    text = issue.body
    if is_feature(issue) and goes_upstream(session, issue.repo):
        text = body.drop_need(text, items.SEND)
    return items.unchecked(text)


def merged_issue(
    session: provider.Session, issue: provider.Details
) -> tuple[provider.Details | None, str]:
    """(the merged PR of the feature of the open issue, the line on the issue);
    no line while an item of it waits. Raises HostError or Failure."""
    pull = merged_pull(session, issue)
    if pull is None or unanswered(session, issue):
        return pull, ""
    return pull, merged_line(session, issue, str(title_branch(issue.title)), pull)


def merged_line(
    session: provider.Session, issue: provider.Details, branch: str, pull: provider.Details
) -> str:
    """The line on issue, which is open while pull, the last PR of its branch, merged.
    Raises HostError or Failure."""
    from . import history

    place = repo_of(session, issue.repo)
    sent = place and upstream_of(*place)
    left = history.past_sends(*place, branch, pull) if place and sent else []
    close = f"`{state_command(issue, 'closed')}`"
    if left:
        assert place is not None  # past_sends needs it
        ws, repo = place
        named = f" --repo {shlex.quote(repo)}" if len(ws.repos) > 1 else ""
        return (
            f"{pull.reference}, the PR of {branch}, merged without "
            f"{', '.join(commit[:12] for commit in left)}; put the work on a new branch: run "
            f"`epc feature start <branch>{named} --title <title>`, then {close}"
        )
    return f"{issue.reference} is open and its PR merged; run {close}"


def check_open(issues: Issues, elsewhere: Collection[tuple[str, str]] = ()) -> list[str]:
    """Names each open feature issue whose feature merged and that has no open item
    (unanswered); refuses two open issues for one branch in one repo.
    Where its merged upstream PR lacks commits of the branch, names the commits.
    elsewhere: the (owner/repo, branch) of each feature whose issue to leave out,
    as is one of another orchestrator.
    Returns the failures."""
    found, failed, titled = [], [], {}
    for repo in issues.repos:
        try:
            found += issues.features([repo])
        except provider.HostError as error:
            failed.append(
                f"cannot read the open feature issues of {repo}: {error}; run `epc sync` again"
            )
    for issue in found:
        titled.setdefault((issue.repo, title_branch(issue.title)), []).append(issue)
    for (repo, branch), held in titled.items():
        if len(held) > 1:
            try:
                issues.feature(branch, repo)
            except Failure as error:
                failed.append(then_rerun(error, "epc sync"))
            continue
        issue = held[0]
        if (repo, branch) in elsewhere or unanswered(issues.session, issue):
            continue
        try:
            # The line names a close, which another orchestrator's feature refuses.
            if owned_body(issues.session, issue) is not None:
                continue
            line = merged_issue(issues.session, issue)[1]
        except (provider.HostError, Failure) as error:
            failed.append(f"{issue.reference}: cannot read its PRs: {error}; run `epc sync` again")
            continue
        if line:
            print(line, flush=True)
    return failed


def closed_pull(
    session: provider.Session,
    repo: str,
    branch: str,
    issue: provider.Details | None = None,
) -> provider.Details | None:
    """The last PR of branch, where it closed unmerged and none is open."""
    pulls = [
        pull
        for pull in session.head_pulls(repo, branch)
        if session.trusted(pull.repo, pull.author)
        and (issue is None or membership.belongs(session, pull, issue))
    ]
    going = any(pull.state in ("open", "draft") for pull in pulls)
    return pulls[-1] if pulls and pulls[-1].state == "closed" and not going else None


def closed_line(
    ws: layout.Workspace,
    repo: str,
    branch: str,
    issue: provider.Details,
    pull: provider.Details,
) -> str:
    """The line on pull, the PR of the open feature issue, which closed unmerged."""
    from . import worktree

    item, root = fix_item(ws, issue), layout.path(ws, repo, branch)
    lead = f"{pull.reference}, the PR of {branch}, closed unmerged"
    # An upstream PR is the user's to reopen.
    if pull.repo == issue.repo:
        reopen = f"run `{state_command(pull, 'open')}`"
    else:
        reopen = f"ask the user to reopen {pull.reference}"
    backlog = f"`epc plan move {item} --backlog`"
    cancel = f"or run `epc plan cancel {item} --reason <text>`"
    if not (root / ".git").exists() or worktree.is_peer(root):
        return f"{lead}; {reopen}; or run {backlog}; {cancel}"
    remove = f"or run `epc worktree remove {shlex.quote(branch)}`, then {backlog}"
    return f"{lead}, and its worktree is {root}; {reopen}; {remove}; {cancel}"


def check_features(
    ws: layout.Workspace,
    issues: Issues,
    features: Mapping[str, Sequence[str]],
    elsewhere: set[tuple[str, str]],
) -> list[str]:
    """Reads each feature of features, {branch: open task folders}.
    A branch whose PR merged gets no line: epc sync's kept line names what is left of it.
    Another with no issue in the repo gets check_issueless.
    Writes only the base of a branch whose base merged (follow_base) and of a PR (check_bases).
    A feature another orchestrator owns prints one line, the owner, and none of its fixes.
    Prints each mismatch with its fix, a line opening with its item or branch;
    `epc:` lines report local work.
    elsewhere gets (owner/repo, branch) of each feature another orchestrator owns
    or whose issue was transferred."""
    failed, session = [], issues.session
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
                if issue is None:
                    work_issues(issues, own, branch, None)
                refusal = owned_body(session, issue) if issue is not None else None
                if refusal:  # the list may lag behind a take
                    issue = read_feature(issues, branch, own)
                    refusal = owned_body(session, issue) if issue is not None else None
                alone = ["rev-list", "--count", f"refs/heads/{branch}", "--not", "--remotes=origin"]
                lacked = int(git(*alone, cwd=primary)) if refusal and local else 0
                ended = None if refusal else merged_work(issues, issue, own, branch)[0]
            except (provider.HostError, Failure) as error:
                if isinstance(error, provider.HostError) and error.status == provider.TRANSFERRED:
                    elsewhere.add((own, branch))
                    print(f"{layout.path(ws, repo, branch)}: {error}", flush=True)
                else:
                    failed.append(unread(branch, error, "epc sync"))
                continue
            if refusal:
                elsewhere.add((own, branch))
                held = (
                    f"; origin does not have {items.plural(lacked, 'commit')} of {branch}"
                    if lacked
                    else ""
                )
                print(f"{layout.path(ws, repo, branch)}: {refusal}{held}", flush=True)
                continue
            repo_tasks = [
                found for found in map(layout.task, tasks) if found and found.repo == repo
            ]
            if ended:
                continue
            if issue is None:
                failed += check_issueless(issues, ws, repo, branch, repo_tasks, local)
            else:
                failed += check_feature(issues, issue, ws, repo, branch, repo_tasks, local)
    failed += check_bases(issues, elsewhere) + check_open(issues, elsewhere)
    # Each step that reads the issues refuses two for one branch; the failure shows once.
    return list(dict.fromkeys(failed))


def check_issueless(
    issues: Issues,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    tasks: Sequence[layout.Task],
    local: bool,
) -> list[str]:
    """Checks a branch without a feature issue; returns the failures.
    tasks: the repo's open task folders; local: whether the repo holds the branch.
    A branch holding a task, whose issue is then closed or names another branch,
    gets an `epc:` line naming each such issue and the fix (issue_fix),
    then `epc sync`'s kept line to follow.
    A branch holding no task gets an `epc:` line with the fix, only where the repo
    holds the branch with commits past its base; a branch only origin holds stays silent."""
    primary = layout.path(ws, repo)
    try:
        ref = base_ref(primary, repo, follow_base(issues, None, ws, repo, branch, local, []))
        held = set(tasks) | {
            task
            for task, _, _ in (own_commits(issues, None, ws, repo, ref, branch) if local else [])
        }
        if not held and not (local and ahead(primary, ref, f"refs/heads/{branch}")):
            return []
    except (provider.HostError, Failure) as error:
        return [f"cannot read the base of {branch} in {repo}: {error}; run `epc sync` again"]
    own = served(ws, repo)[1]
    numbered = sorted({task.number for task in held})
    try:
        fix = issue_fix(issues, own, branch)
    except provider.HostError as error:
        return [unread(branch, error, "epc sync")]
    lacks = f"epc: {branch} has no open feature issue in {own}"
    if numbered:
        named = ", ".join(f"{own}#{number}" for number in numbered)
        other = "which is closed or names" if len(numbered) == 1 else "which are closed or name"
        lacks += f" and has tasks of {named}, {other} another branch"
    kept = ", then follow its kept line" if numbered else ""
    print(f"{lacks}; {fix}{kept}", flush=True)
    return []


def skipped(issue: provider.Details, task: layout.Task, repo: str | None = None) -> str:
    """repo: the repo of the open task folder, which adds the fix."""
    line = f"{issue.reference}: no line for the task {task}, which names issue #{task.number}"
    return (
        line
        if repo is None
        else (
            f"{line}; remove its task folder and add the task as "
            f"{repo}#{issue.number}.{next_k(issue, repo)}"
        )
    )


def next_k(issue: provider.Details, repo: str) -> int:
    return next_number(issue.body, repo, issue.number)


def next_number(text: str, repo: str, number: int) -> int:
    """Counts each name a line opens with, in a fence too, and each one in an unread line."""
    lines = body.lines_of(text)[0]
    unread = re.findall(layout.NAME, " ".join(unread_lines(lines, number)))
    names = [*unread, *filter(None, map(fields.opening_task, lines))]
    named = (layout.Task(repo, name) for name in names)
    return 1 + max((task.k for task in named if task.number == number), default=0)


def finish_command(task: str, branch: str | None = None, message: str | None = None) -> str:
    words = [*([branch] if branch else []), *(["-m", message] if message else [])]
    return " ".join(["epc task finish", task, quoted(words)]).rstrip()


def check_feature(
    issues: Issues,
    issue: provider.Details,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    tasks: Sequence[layout.Task],
    local: bool,
) -> list[str]:
    """Reads origin's branch in place of the local one where origin's is ahead.
    Returns the failures.
    tasks: the repo's open task folders; local: whether the repo holds the branch."""
    primary = layout.path(ws, repo)
    held_ref, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    failed: list[str] = []
    try:
        base = follow_base(issues, issue, ws, repo, branch, local, failed)
        ref = base_ref(primary, repo, base)
        forward = local and has_ref(primary, remote) and is_ancestor(primary, held_ref, remote)
        head = remote if forward else held_ref
        squashed = [
            (task, commit)
            for task, commit, _ in (
                own_commits(issues, issue, ws, repo, ref, branch, head) if local else []
            )
        ]
        lacked = {
            commit
            for _, commit in squashed
            if forward and not is_ancestor(primary, commit, held_ref)
        }
    except (provider.HostError, Failure, items.Failure) as error:
        return [
            *failed,
            f"{issue.reference}: cannot read its task lines: {error}; run `epc sync` again",
        ]
    entries = task_lines(body.lines_of(issue.body)[0], repo)
    for task in tasks:
        held = entries.get(task)
        if task.number == issue.number and (held is None or held[1].rank == fields.PLANNED):
            state = f"its line says {held[1].status}" if held else "it has no line"
            print(
                f"{issue.reference}: task {task} has a task folder, but {state}; "
                f"run `epc task start {task}`",
                flush=True,
            )
        elif task.number != issue.number:
            print(skipped(issue, task, repo), flush=True)
    unfinished = []
    for task, commit in squashed:
        held = entries.get(task)
        if task.number == issue.number and (held is None or held[1].rank != fields.DONE):
            unfinished.append((task, commit))
        elif task.number != issue.number:
            print(skipped(issue, task), flush=True)
    failed += check_pull(issues, issue, ws, repo, branch, ref, unfinished, lacked)
    return failed + check_closed(issues, issue, ws, repo, branch)


def check_pull(
    issues: Issues,
    issue: provider.Details,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str,
    unfinished: Sequence[tuple[layout.Task, str]] = (),
    lacked: Collection[str] = (),
) -> list[str]:
    """unfinished: (task, commit) pairs on the branch whose line names no commit, oldest first.
    lacked: the commits origin's branch alone holds, whose fix first moves the local branch.
    The newest such task names both fixes in one line."""
    failed, last = missing_pull(issues, issue, ws, repo, branch, base)
    own = served(ws, repo)[1]
    if last is not None and unfinished:
        last = unfinished[-1][0]
    for task, commit in unfinished:
        missing = f", and {branch} of {own} has no PR" if task == last else ""
        at, take = branch, ""
        if commit in lacked:
            at, take = f"origin/{branch}", f"`{add_command(ws, repo, branch, take=True)}`, then "
        print(
            f"{issue.reference}: task {task} is on {at} as {commit[:12]} but its line does not name a commit{missing}; "
            f"run {take}`{finish_command(task, branch)}`",
            flush=True,
        )
    if last is not None and last not in dict(unfinished):
        print(f"{branch} of {own} has no PR; run `{finish_command(last, branch)}`", flush=True)
    return failed


def missing_pull(
    issues: Issues,
    issue: provider.Details,
    ws: layout.Workspace,
    repo: str,
    branch: str,
    base: str,
) -> tuple[list[str], layout.Task | None]:
    """Returns (the failures, the task of the newest task commit the branch origin holds past base,
    where no PR exists, else None); none in a repo with an upstream (upstream_of).
    Names an open PR of branch by an author outside the core trust level,
    which blocks the PR `epc` opens."""
    session, primary, own = issues.session, layout.path(ws, repo), served(ws, repo)[1]
    ref = f"refs/remotes/origin/{branch}"
    if upstream_of(ws, repo) or not has_ref(primary, ref):
        return [], None
    try:
        if not ahead(primary, base, ref):
            return [], None
        pulls = session.head_pulls(own, branch)
        if any(membership.belongs(session, pull, issue) for pull in pulls):
            return [], None
        tasks = [task for task, _, _ in own_commits(issues, issue, ws, repo, base, branch, ref)]
    except (provider.HostError, Failure) as error:
        return [f"cannot read the PRs of {branch} in {own}: {error}; run `epc sync` again"], None
    held = next(
        (
            pull
            for pull in pulls
            if pull.state in ("open", "draft") and not session.trusted_open(pull)
        ),
        None,
    )
    if held is not None:
        print(outsider_pull(held), flush=True)
        return [], None
    return [], tasks[-1] if tasks else None


def check_closed(
    issues: Issues, issue: provider.Details, ws: layout.Workspace, repo: str, branch: str
) -> list[str]:
    own = served(ws, repo)[1]
    try:
        pull = closed_pull(issues.session, own, branch, issue)
    except provider.HostError as error:
        return [f"cannot read the PRs of {branch} in {own}: {error}; run `epc sync` again"]
    if pull is not None:
        print(closed_line(ws, repo, branch, issue, pull), flush=True)
    return []
