"""The feature issue of a branch and its task lines.

A feature's issue is the open issue of a repo of the workspace, opened by an author with write
access, whose title opens with `<branch>`:. Its `## Tasks` section holds a line per task, the
status after the line's last `: `:

    - [ ] <n> <title>: Planned
    - [ ] <n> <title>: In progress (`task/<branch>/<n>`)
    - [x] <n> <title>: <commit>    twelve hex digits; <owner>/<repo>@<commit> for a commit of
                                   another repo, Done for a private repo's in a public issue

A line moves forward only: Planned (the status Planned, or none), In progress (any other unchecked
status), done (checked).

Usage: Start(ws, repo, branch, task, title) before epc worktree add --task makes the worktree,
       then .write(); land(ws, repo, branch, task, commit, summary) after epc worktree squash;
       sync_tasks(ws, session, repos, features) in epc sync.

Environment: those of epicycle.provider.
"""

import re
import sys

from . import body, config, epic, layout, provider
from .branches import default_base, has_ref, task_branch
from .workspace import Failure, git

TASKS = "Tasks"
# A task line: its box, its task's name up to a space or a colon, the rest.
LINE = re.compile(r"- \[([ xX])\] ([^\s:]+)(.*)")
BASE_LINE = re.compile(r"\s*-\s+Base:\s*(\S+).*")
# A commit header's summary, after its conventional type and scope.
SUMMARY = re.compile(r"[A-Za-z]+(?:\([^)]*\))?!?: (.+)")
PLANNED, STARTED, DONE = range(3)


def summary(message):
    """The summary of a commit message's header."""
    header = message.strip().split("\n", 1)[0].strip()
    match = SUMMARY.fullmatch(header)
    return match.group(1) if match else header


def title_branch(title):
    """The branch a feature issue's title names; None for another title."""
    match = epic.FEATURE_TITLE.match(title)
    return match.group(1) if match else None


def started(branch, task):
    return f"In progress (`{task_branch(branch, task)}`)"


def title_status(rest):
    """(title, status) of a task line's text after its task's name."""
    if rest.startswith(":"):
        return "", rest[1:].strip()
    title, colon, status = rest.strip().rpartition(": ")
    return (title, status.strip()) if colon else (rest.strip(), "")


def task_lines(lines):
    """task -> (its line's index, title, rank) of the Tasks section of lines; the first line of a
    task counts."""
    span = body.section(lines, TASKS)
    if span is None:
        return {}
    out = {}
    for index in body.unfenced(lines):
        match = LINE.fullmatch(lines[index].rstrip()) if span[0] < index < span[1] else None
        if not match or match.group(2) in out:
            continue
        title, status = title_status(match.group(3))
        rank = DONE if match.group(1) != " " else PLANNED if status in ("", "Planned") else STARTED
        out[match.group(2)] = index, title, rank
    return out


def render(task, title, rank, status):
    return f"- [{'x' if rank == DONE else ' '}] {task}{' ' + title if title else ''}: {status}"


def put(text, task, rank, status, title=None):
    """text with the line of task moved forward to rank and status; a task without a line gains
    one where title is given, after the section's last task line, a body without the Tasks
    section gaining it at its end."""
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
    if found:
        last = max(index for index, _, _ in found.values())
        while last + 1 < span[1] and lines[last + 1].strip() and lines[last + 1][:1].isspace():
            last += 1
    else:
        last = max(index for index in range(span[0], span[1]) if index == span[0] or lines[index].strip())
    lines[last + 1:last + 1] = ["", line] if last == span[0] else [line]
    return newline.join(lines)


class Edit:
    """An edit of a body moving task lines forward, each (task, rank, status, title) in turn;
    changes: the lines its last call moved."""

    def __init__(self, moves):
        self.moves, self.changes = moves, []

    def __call__(self, text):
        self.changes = []
        for task, rank, status, title in self.moves:
            changed = put(text, task, rank, status, title)
            if changed != text:
                self.changes.append(f"task {task}: {status}")
                text = changed
        return text


def write(session, issue, moves):
    """Moves issue's task lines forward; prints each line moved."""
    edit = Edit(moves)
    if session.edit_body(issue.repo, issue.number, edit):
        for change in edit.changes:
            print(f"{issue.reference} {change}")
        sys.stdout.flush()


def served(ws, repo):
    """(the provider serving the origin of ws's repo, its owner/repo there), or (None, None)."""
    return provider.provider(config.origin(ws.repos[repo]))


class Issues:
    """The open issues of repos through session, each repo's read once."""

    def __init__(self, session, repos):
        self.session, self.repos, self.listed = session, repos, {}

    def feature(self, branch):
        """The feature issue of branch; None for none. Refuses two."""
        found = []
        for repo in self.repos:
            if repo not in self.listed:
                self.listed[repo] = self.session.open_issues(repo)
            found += [issue for issue in self.listed[repo]
                      if title_branch(issue.title) == branch and self.session.trusted(issue.repo, issue.author)]
        if len(found) > 1:
            raise Failure(f"{' and '.join(issue.reference for issue in found)} are each titled for {branch}; "
                          "close all but one")
        return found[0] if found else None


def no_issue(branch):
    return f"{branch} has no feature issue; open one titled \"`{branch}`: <summary>\""


def unread(branch, error):
    """The line of a failure to find branch's feature issue: a refusal as it stands, a host
    failure named."""
    if isinstance(error, provider.HostError):
        return f"epc: the feature issue of {branch} went unread: {error}; rerun epc sync"
    return f"{error}; rerun epc sync"


def unwritten(issue, task, error):
    print(f"{issue.reference}: task {task}'s line went unwritten: {error}; rerun epc sync")
    sys.stdout.flush()


def commit_ref(session, issue, repo, commit):
    """The status of a task line done by commit of repo on issue; prints a note for a commit left
    out."""
    if repo.lower() == issue.repo.lower():
        return commit[:12]
    if session.public(issue.repo) and not session.public(repo):
        print(f"{repo}@{commit[:12]} left out of {issue.reference}: a commit of a private repo in a public issue")
        return "Done"
    return f"{repo}@{commit[:12]}"


class Start:
    """The In progress line of the task epc worktree add --task makes: the issue read and the
    line's refusals before the worktree, the line written after. A host failure warns."""

    def __init__(self, ws, repo, branch, task, title):
        if title is not None and (not title.strip() or "\n" in title):
            raise Failure("--title takes the task's title, one line")
        self.branch, self.task, self.title, self.issue = branch, task, title, None
        host, _ = served(ws, repo)
        if host is None:
            return
        try:
            self.session = provider.session_of(host)
            issue = Issues(self.session, epic.workspace_repos(ws.root, host)).feature(branch)
        except provider.HostError as error:
            print(unread(branch, error), flush=True)
            return
        if issue is None:
            raise Failure(no_issue(branch))
        if task not in task_lines(body.lines_of(issue.body)[0]) and title is None:
            raise Failure(f"{issue.reference} lists no task {task} under ## {TASKS}; add its line, or pass "
                          "--title <title>")
        self.issue = issue

    def write(self):
        if self.issue is None:
            return
        try:
            write(self.session, self.issue, [(self.task, STARTED, started(self.branch, self.task), self.title)])
        except provider.HostError as error:
            unwritten(self.issue, self.task, error)


def land(ws, repo, branch, task, commit, title):
    """Checks the line of task on the feature issue of branch with commit, of ws's repo; a task
    without a line gains one, title its title. A failure warns."""
    host, own = served(ws, repo)
    if host is None:
        return
    try:
        session = provider.session_of(host)
        issue = Issues(session, epic.workspace_repos(ws.root, host)).feature(branch)
    except (provider.HostError, Failure) as error:
        print(unread(branch, error), flush=True)
        return
    if issue is None:
        print(f"epc: {no_issue(branch)}, then run epc sync")
        return
    try:
        write(session, issue, [(task, DONE, commit_ref(session, issue, own, commit), title)])
    except provider.HostError as error:
        unwritten(issue, task, error)


def feature_named(pull):
    """(owner/repo, number) of the issue the PR's Feature line names; None without one."""
    for line in pull.body.replace("\r\n", "\n").split("\n"):
        match = epic.FEATURE_LINE.fullmatch(line)
        if match:
            return epic.reference(match.group(1), pull.repo)
    return None


def merged_feature(session, repo, branch, issue):
    """The feature issue a merged PR of branch in repo belongs to: issue, or for None any feature
    issue of branch; None where no such PR merged."""
    for pull in session.head_pulls(repo, branch):
        named = feature_named(pull) if pull.state == "merged" and session.trusted(repo, pull.author) else None
        if named is None:
            continue
        if issue is not None:
            if epic.key(named) == issue.key:
                return issue
            continue
        found = session.details(*named)
        if title_branch(found.title) == branch and session.trusted(found.repo, found.author):
            return found
    return None


def base_named(issues, issue):
    """(the branch issue's Base line names, its feature issue or None); None without the line. A
    branch named takes its open feature issue. Refuses an issue named that is no feature issue."""
    lines = body.lines_of(issue.body)[0]
    for index in body.unfenced(lines):
        match = BASE_LINE.fullmatch(lines[index])
        if not match:
            continue
        ref = epic.reference(match.group(1), issue.repo)
        if ref is None:
            branch = match.group(1).strip("`")
            return branch, issues.feature(branch)
        found = issues.session.details(*ref)
        branch = title_branch(found.title)
        if found.kind != "issue" or branch is None or not issues.session.trusted(found.repo, found.author):
            raise Failure(f"the Base line of {issue.reference} names {found.reference}, no feature issue")
        return branch, found
    return None


def base_branch(issues, issue, ws, repo):
    """The base branch of issue's feature in ws's repo: the branch its Base line names, else
    origin's default branch; a base whose feature merged gives way to that feature's base."""
    primary, own = layout.path(ws, repo), served(ws, repo)[1]
    seen, current = {issue.key}, issue
    while True:
        named = base_named(issues, current)
        if named is None:
            return default_base(primary, repo)[0]
        merged = merged_feature(issues.session, own, *named)
        if merged is None or merged.key in seen:
            return named[0]
        seen.add(merged.key)
        current = merged


def landings(primary, base, branch):
    """(task, commit, summary) of each Task trailer of base..branch in the repo of primary, oldest
    first."""
    log = git("log", "--reverse", "--no-show-signature",
              "--format=%H%x00%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
              f"{base}..refs/heads/{branch}", cwd=primary)
    out = []
    for entry in log.split("\x02"):
        commit, _, rest = entry.strip("\n").partition("\x00")
        tasks, _, subject = rest.partition("\x00")
        out += [(task.strip(), commit, summary(subject)) for task in tasks.split(",") if task.strip()]
    return out


def base_ref(primary, repo, branch):
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        if has_ref(primary, ref):
            return ref
    raise Failure(f"the base {branch} names no branch of {repo}, local or of origin")


def sync_tasks(ws, session, repos, features):
    """Moves forward the task lines of each feature issue of features, {branch: its open task
    folders}, among ws's repos session serves, repos their owner/repo: a task a Task trailer of
    <base>..<branch> names is done, gaining a line where it has none; an open folder's Planned
    task is In progress. Returns the failures."""
    failed, issues = [], Issues(session, repos)
    for branch, tasks in features.items():
        held = [repo for repo in ws.repos if served(ws, repo)[0] is session.host
                and (layout.path(ws, repo) / ".git").is_dir()
                and has_ref(layout.path(ws, repo), f"refs/heads/{branch}")]
        if not held:
            continue
        try:
            issue = issues.feature(branch)
        except (provider.HostError, Failure) as error:
            failed.append(unread(branch, error).removeprefix("epc: "))
            continue
        if issue is None:
            print(f"epc: {no_issue(branch)} to track its tasks")
            continue
        try:
            moves = [(task, STARTED, started(branch, task), None) for task in tasks]
            for repo in held:
                primary = layout.path(ws, repo)
                base = base_ref(primary, repo, base_branch(issues, issue, ws, repo))
                moves += [(task, DONE, commit_ref(session, issue, served(ws, repo)[1], commit), title)
                          for task, commit, title in landings(primary, base, branch)]
            write(session, issue, moves)
        except (provider.HostError, Failure) as error:
            failed.append(f"{issue.reference}: its task lines went unwritten: {error}; rerun epc sync")
    return failed
