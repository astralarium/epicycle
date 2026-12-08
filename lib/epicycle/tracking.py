"""The feature issue of a branch, its task lines, its base and its PRs.

A feature's issue is the open issue of a repo of the workspace, opened by an author with write
access, whose title opens with `<branch>`:. Its `## Tasks` section holds a line per task, the
status after the line's last `: `:

    - [ ] <n> <title>: Planned
    - [ ] <n> <title>: In progress (`task/<branch>/<n>`)
    - [x] <n> <title>: <commit>    twelve hex digits; <owner>/<repo>@<commit> for a commit of
                                   another repo, Done for a private repo's in a public issue

A line moves forward only: Planned (the status Planned, or none), In progress (any other unchecked
status), done (checked).

A PR of the branch's head in its own repo belongs to the feature while open, and where its
`- Feature:` line names the issue. A repo whose branch has none gains a draft PR into the
feature's base, its body the Feature line and `## Needs you`.

Usage: Start(ws, repo, branch, task, title) before epc worktree add --task makes the worktree,
       then .write(); Based(ws, repos, branch, base) before epc worktree add <branch> makes the
       worktrees, then .write(base); land(ws, repo, branch, task, commit, summary) after epc
       worktree squash's push; sync_features(ws, session, repos, features) in epc sync.

Environment: those of epicycle.provider.
"""

import re
import subprocess
import sys

from . import body, config, epic, items, layout, provider
from .branches import default_base, has_ref, task_branch
from .workspace import Failure, git

TASKS = "Tasks"
# A task line: its box, its task's name up to a space or a colon, the rest.
LINE = re.compile(r"- \[([ xX])\] ([^\s:]+)(.*)")
BASE_LINE = re.compile(r"\s*-\s+Base:\s*(\S+).*")
TOP_ITEM = re.compile(r"- \S")
NEEDS_YOU = "Needs you"
IDLE = "Nothing: agents are working."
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


def in_body(repo, number, within):
    """The reference to repo#number in a body of within's item: #<n> in its own repo."""
    return f"#{number}" if repo.lower() == within.lower() else f"{repo}#{number}"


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


def unread(branch, error, then="rerun epc sync"):
    """The line of a failure to find branch's feature issue: a refusal as it stands, a host
    failure named; then: its next step."""
    if isinstance(error, provider.HostError):
        return f"epc: the feature issue of {branch} went unread: {error}; {then}"
    return f"{error}; {then}"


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
    """Checks the line of task on the feature issue of branch with commit, of ws's repo, a task
    without a line gaining one, title its title; then opens the feature's PR in repo where none
    belongs to it, refreshing the lists of the issue's epic. A failure warns."""
    host, own = served(ws, repo)
    if host is None:
        return
    try:
        session = provider.session_of(host)
        issues = Issues(session, epic.workspace_repos(ws.root, host))
        issue = issues.feature(branch)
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
    try:
        pull = open_pull(issues, issue, ws, repo, branch, base_branch(issues, issue, ws, repo))
        found = pull and epic_of(session, issue)
    except (provider.HostError, Failure) as error:
        print(f"epc: {unmade(branch, own, error)}", flush=True)
        return
    if found:
        try:
            epic.refresh(session, *found, issues.repos)
        except (provider.HostError, items.Failure) as error:
            print(f"{found[0]}#{found[1]}: its lists went unwritten: {error}; rerun epc sync", flush=True)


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


def held_base(primary, branch):
    """The branch.<branch>.epicycleBase of the repo of primary; None where unset."""
    run = subprocess.run(["git", "config", "--get", f"branch.{branch}.epicycleBase"], cwd=primary,
                         capture_output=True, text=True, env=config.project_env())
    return run.stdout.strip() or None if run.returncode == 0 else None


def base_branch(issues, issue, ws, repo):
    """The base branch of issue's feature in ws's repo: the branch its Base line names, else the
    base the branch holds in the repo, else origin's default branch; a base whose feature merged
    gives way to that feature's base."""
    primary, own = layout.path(ws, repo), served(ws, repo)[1]
    seen, current = {issue.key}, issue
    while True:
        named = base_named(issues, current)
        if named is None:
            held, default = held_base(primary, title_branch(current.title)), default_base(primary, repo)[0]
            if held is None or held == default:
                return default
            named = held, issues.feature(held)
        merged = merged_feature(issues.session, own, *named)
        if merged is None or merged.key in seen:
            return named[0]
        seen.add(merged.key)
        current = merged


def with_base(text, base):
    """text with the line `- Base: <base>` after the list opening it, else ahead of it; text
    holding a Base line as it is."""
    lines, newline = body.lines_of(text)
    if any(BASE_LINE.fullmatch(lines[index]) for index in body.unfenced(lines)):
        return text
    line = f"- Base: {base}"
    if lines and TOP_ITEM.match(lines[0]):
        end = next((index for index, held in enumerate(lines) if not TOP_ITEM.match(held)), len(lines))
        return newline.join(lines[:end] + [line] + lines[end:])
    kept = body.trimmed(lines)
    return newline.join([line] + ([""] + kept if kept else []))


class Based:
    """The feature's base of epc worktree add <branch> from its issue, read before the worktrees:
    bases, repo -> the base its issue's Base line gives, for each repo of repos; a base differing
    from it refused. A host failure warns."""

    def __init__(self, ws, repos, branch, base):
        self.bases, self.issue, self.named = {}, None, False
        host, _ = served(ws, repos[0])
        if host is None:
            return
        try:
            self.issues = Issues(provider.session_of(host), epic.workspace_repos(ws.root, host))
            issue = self.issues.feature(branch)
            if issue is None:
                return
            self.named = base_named(self.issues, issue) is not None
            if self.named:
                self.bases = {repo: base_branch(self.issues, issue, ws, repo) for repo in repos
                              if served(ws, repo)[0] is host}
        except provider.HostError as error:
            print(unread(branch, error, "its base stays local"), flush=True)
            self.bases = {}
            return
        self.issue = issue

    def refusal(self, repo, base):
        """The refusal of base, a branch name, for repo; None for the issue's base or none."""
        found = self.bases.get(repo)
        if self.named and found is not None and found != base:
            return f"the base of {self.issue.reference} is {found}; pass --base {found}"
        return None

    def write(self, base):
        """Writes the Base line naming base, a branch name, into an issue without one."""
        if self.issue is None or self.named:
            return
        try:
            try:
                found = self.issues.feature(base)
            except Failure:
                found = None
            text = in_body(found.repo, found.number, self.issue.repo) if found else f"`{base}`"
            if self.issues.session.edit_body(self.issue.repo, self.issue.number, lambda held: with_base(held, text)):
                print(f"{self.issue.reference} Base: {text}", flush=True)
        except provider.HostError as error:
            print(f"{self.issue.reference}: its Base line went unwritten: {error}; add - Base: `{base}`", flush=True)


def epic_of(session, issue):
    """The epic, (owner/repo, number), the open milestone holding issue names; None."""
    if not issue.milestone:
        return None
    for milestone in session.milestones(issue.repo, "open"):
        if milestone.title == issue.milestone:
            named = epic.epics_named(milestone.description)
            return named[0] if named else None
    return None


def belongs(session, pull, issue):
    """Whether the PR of the head of issue's branch belongs to issue: open, or its Feature line
    naming issue."""
    if pull.state in ("open", "draft"):
        return True
    named = feature_named(pull)
    return named is not None and epic.key(named) == issue.key and session.trusted(pull.repo, pull.author)


def open_pull(issues, issue, ws, repo, branch, base):
    """The feature's draft PR of branch into base in ws's repo, made where no PR of the repo
    belongs to issue; None for one that belongs. Prints the PR made."""
    session, own = issues.session, served(ws, repo)[1]
    if any(belongs(session, pull, issue) for pull in session.head_pulls(own, branch)):
        return None
    title = f"{branch.partition('/')[0]}: {issue.title[epic.FEATURE_TITLE.match(issue.title).end():].strip()}"
    hidden = session.public(own) and not session.public(issue.repo)
    lines = [] if hidden else [f"- Feature: {in_body(issue.repo, issue.number, own)}", ""]
    found = epic_of(session, issue)
    milestone = next((held for held in session.milestones(own, "open")
                      if found and epic.key(found) in map(epic.key, epic.epics_named(held.description))), None)
    pull = session.create_pull(own, branch, base, title, "\n".join(lines + [f"## {NEEDS_YOU}", "", IDLE]))
    print(f"{pull.reference} opened: {'draft ' if pull.state == 'draft' else ''}PR of {branch} into {base}")
    if hidden:
        print(f"{issue.reference} left out of {pull.reference}: an issue of a private repo in a public PR")
    if milestone is not None:
        try:
            session.set_milestone(own, pull.number, milestone.number)
        except provider.HostError as error:
            print(f"{pull.reference}: its milestone went unset: {error}; set it to {milestone.title}")
    sys.stdout.flush()
    return pull


def unmade(branch, repo, error):
    return f"the PR of {branch} in {repo} went unmade: {error}; rerun epc sync"


def ahead(primary, base, ref):
    """Whether ref holds commits outside base in the repo of primary."""
    return git("rev-list", "-1", ref, "--not", base, cwd=primary) != ""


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


def sync_features(ws, session, repos, features):
    """For each feature issue of features, {branch: its open task folders}, among ws's repos
    session serves, repos their owner/repo: moves its task lines forward, a task a Task trailer of
    <base>..<branch> names done, gaining a line where it has none, an open folder's Planned task
    In progress; then opens the feature's PR in each repo whose origin holds the branch ahead of
    its base, where none belongs to it. The epics' lists are epic.sync_host's, which follows.
    Returns the failures."""
    failed, issues = [], Issues(session, repos)
    primaries = {repo: layout.path(ws, repo) for repo in ws.repos
                 if served(ws, repo)[0] is session.host and (layout.path(ws, repo) / ".git").is_dir()}
    for branch, tasks in features.items():
        local = [repo for repo, primary in primaries.items() if has_ref(primary, f"refs/heads/{branch}")]
        pushed = [repo for repo, primary in primaries.items() if has_ref(primary, f"refs/remotes/origin/{branch}")]
        if not local and not pushed:
            continue
        try:
            issue = issues.feature(branch)
        except (provider.HostError, Failure) as error:
            failed.append(unread(branch, error).removeprefix("epc: "))
            continue
        if issue is None:
            print(f"epc: {no_issue(branch)} to track its tasks")
            continue
        bases = {}

        def base(repo):
            if repo not in bases:
                bases[repo] = base_branch(issues, issue, ws, repo)
            return bases[repo]

        try:
            moves = [(task, STARTED, started(branch, task), None) for task in tasks]
            for repo in local:
                ref = base_ref(primaries[repo], repo, base(repo))
                moves += [(task, DONE, commit_ref(session, issue, served(ws, repo)[1], commit), title)
                          for task, commit, title in landings(primaries[repo], ref, branch)]
            write(session, issue, moves)
        except (provider.HostError, Failure) as error:
            failed.append(f"{issue.reference}: its task lines went unwritten: {error}; rerun epc sync")
        for repo in pushed:
            try:
                if ahead(primaries[repo], base_ref(primaries[repo], repo, base(repo)), f"refs/remotes/origin/{branch}"):
                    open_pull(issues, issue, ws, repo, branch, base(repo))
            except (provider.HostError, Failure) as error:
                failed.append(unmade(branch, served(ws, repo)[1], error))
    return failed
