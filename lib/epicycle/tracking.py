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

A repo whose branch has no PR of the feature gains a draft PR into the feature's base, its body the
Feature line, unless that line is hidden, and `## Needs attention`. A change, a feature of one task
(task 1), has no issue: its first landing opens its PR (membership.change_pull), titled by the
landed commit, and writes no task line; a second task, or task 1 again once it landed, needs the
issue. Once the issue opens, the change's open PR, or epc's own, gains its Feature line, or, where
that line is hidden, the issue gains the PR's `- Change:` line. A base gives way (merged_base) where
its feature merged: a feature's base to that feature's base, an open PR's base to the merged PR's
base. An open feature issue closes once a PR of it merged in each repo holding its branch or such a
PR, none is open and `## Needs attention` holds no unchecked item.

Statuses, best effort and silent: a feature issue turns In progress at its first task, its epic
In progress with it (epic.start); closing it as merged sets its status Done.

Usage: Start(ws, repo, branch, task, title) before epc worktree add --task makes the worktree,
       then .write(); Based(ws, repos, branch, base) before epc worktree add <branch> makes the
       worktrees, then .write(base); land(ws, repo, branch, task, commit, summary) after epc
       worktree squash's push; sync_features(ws, session, repos, features) in epc sync.

Environment: those of epicycle.provider.
"""

import re
import subprocess
import sys

from . import body, config, epic, items, layout, membership, provider
from .branches import default_base, has_ref, task_branch
from .workspace import Failure, git

TASKS = "Tasks"
# A task line: its box, its task's name up to a space or a colon, the rest.
LINE = re.compile(r"- \[([ xX])\] ([^\s:]+)(.*)")
BASE_LINE = re.compile(r"\s*-\s+Base:\s*(\S+).*")
TOP_ITEM = re.compile(r"- \S")
IDLE = "Nothing: agents are working."
# A commit header's summary, after its conventional type and scope.
SUMMARY = re.compile(r"[A-Za-z]+(?:\([^)]*\))?!?: (.+)")
PLANNED, STARTED, DONE = range(3)
# The task of a change, a feature without an issue.
CHANGE_TASK = "1"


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

    def opened(self, repo):
        if repo not in self.listed:
            self.listed[repo] = self.session.open_issues(repo)
        return self.listed[repo]

    def features(self):
        """The open feature issues of the repos, each by a trusted author."""
        return [issue for repo in self.repos for issue in self.opened(repo)
                if title_branch(issue.title) is not None and self.session.trusted(issue.repo, issue.author)]

    def feature(self, branch):
        """The feature issue of branch; None for none. Refuses two."""
        found = [issue for repo in self.repos for issue in self.opened(repo)
                 if title_branch(issue.title) == branch and self.session.trusted(issue.repo, issue.author)]
        if len(found) > 1:
            raise Failure(f"{' and '.join(issue.reference for issue in found)} are each titled for {branch}; "
                          "close all but one")
        return found[0] if found else None


def no_issue(branch):
    return f"{branch} has no feature issue; open one titled \"`{branch}`: <summary>\""


def second_task(branch, task):
    return (f"{branch} is a change, one task without a feature issue; task {task} needs the issue: open one "
            f"titled \"`{branch}`: <summary>\"")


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
        print(f"{issue.reference}: {repo}@{commit[:12]} left out: a commit of a private repo in a public issue")
        return "Done"
    return f"{repo}@{commit[:12]}"


def change_landed(ws, repo, branch, issues):
    """Whether a Task trailer of task 1 lies on branch past its base in ws's repo; a primary checkout,
    branch or base absent or unread counts as none."""
    primary = layout.path(ws, repo)
    if not (primary / ".git").exists() or not has_ref(primary, f"refs/heads/{branch}"):
        return False
    try:
        base = base_ref(primary, repo, base_branch(issues, None, ws, repo, branch))
        return any(task == CHANGE_TASK for task, _, _ in landings(primary, base, branch))
    except (provider.HostError, Failure):
        return False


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
            issues = Issues(self.session, epic.workspace_repos(ws.root, host))
            issue = issues.feature(branch)
        except provider.HostError as error:
            print(unread(branch, error), flush=True)
            return
        if issue is None:
            if task != CHANGE_TASK:
                raise Failure(second_task(branch, task))
            if any(change_landed(ws, other, branch, issues) for other in ws.repos if served(ws, other)[0] is host):
                raise Failure(f"{branch} is a change whose task 1 landed; its next task needs the feature issue: "
                              f"open one titled \"`{branch}`: <summary>\"")
            return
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
        progress(self.session, self.issue)


def progress(session, issue):
    """Moves issue's status to In progress, and its epic's with it (epic.start); best effort."""
    if not session.advance(issue, "In progress"):
        return
    try:
        found = epic_of(session, issue)
        if found:
            epic.start(session, epic.epic_issue(session, *found), session.sub_issues(*found))
    except (provider.HostError, items.Failure):
        pass


def land(ws, repo, branch, task, commit, title):
    """Checks the line of task on the feature issue of branch with commit, of ws's repo and the
    branch's head, a task without a line gaining one, title its title; then opens the feature's PR
    in repo where none belongs to it (open_pull), refreshing the lists of the issue's epic. A
    change's task 1 opens the change's PR alone, titled by title. A failure warns."""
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
    if issue is None and task != CHANGE_TASK:
        print(f"epc: {no_issue(branch)}, then run epc sync")
        return
    if issue is not None:
        try:
            write(session, issue, [(task, DONE, commit_ref(session, issue, own, commit), title)])
        except provider.HostError as error:
            unwritten(issue, task, error)
    try:
        pull = open_pull(issues, issue, ws, repo, branch, base_branch(issues, issue, ws, repo, branch),
                         head=commit, title=title)
        found = pull and issue and epic_of(session, issue)
    except (provider.HostError, Failure) as error:
        print(f"epc: {unmade(branch, own, error)}", flush=True)
        return
    if found:
        try:
            epic.refresh(session, *found, issues.repos)
        except epic.Misdirected as error:
            print(error, flush=True)
        except (provider.HostError, items.Failure) as error:
            print(f"{found[0]}#{found[1]}: its lists went unwritten: {error}; rerun epc sync", flush=True)


def merged_base(issues, repo, primary, branch, issue, seen=frozenset()):
    """(the newest merged PR by which base branch of repo, primary its checkout or None, gives way,
    its feature issue: issue, or for None the feature issue of branch its Feature line names); None
    while a trusted PR of branch is open or where no such PR merged. The PR: of the repo's own
    branch, a writer's push; its Feature line naming the issue, or, with no line, opened no earlier
    than the issue or named by the issue's Change line (membership.recorded), and merged into the
    default branch or a base of the issue's base_chain. A PR made before the kit wrote the line
    counts for an issue open or named by a Base line: a PR on a base whose issue closed keeps its
    base. seen: the issue keys whose chains are being read."""
    session = issues.session
    pulls = session.head_pulls(repo, branch)
    if any(map(session.trusted_open, pulls)):
        return None
    default = default_of(issues, repo, primary)
    for pull in reversed(pulls):
        if pull.state != "merged":
            continue
        named = membership.feature_named(pull)
        found = issue if issue is not None else named_feature(session, named, branch)
        if found is None:
            continue

        def chain():
            return () if found.key in seen else base_chain(issues, found, primary, repo, seen)

        if ((named is not None and membership.key(named) == found.key)
                or (named is None and membership.recorded(pull, found)
                    and (pull.base == default or pull.base in chain()))):
            return pull, found
    return None


def named_feature(session, named, branch):
    """The trusted author's feature issue of branch named, an (owner/repo, number); None for any
    other or a gone item."""
    if named is None:
        return None
    try:
        found = session.details(*named)
    except provider.HostError as error:
        if error.status not in epic.GONE:
            raise
        return None
    return found if title_branch(found.title) == branch and session.trusted(found.repo, found.author) else None


def base_named(issues, issue):
    """(the branch issue's Base line names, its feature issue or None); None without the line. A
    branch named takes its open feature issue. Refuses an issue named that is no feature issue."""
    lines = body.lines_of(issue.body)[0]
    for index in body.unfenced(lines):
        match = BASE_LINE.fullmatch(lines[index])
        if not match:
            continue
        ref = membership.reference(match.group(1), issue.repo)
        if ref is None:
            branch = match.group(1).strip("`")
            return branch, issues.feature(branch)
        found = issues.session.details(*ref)
        branch = title_branch(found.title)
        if found.kind != "issue" or branch is None or not issues.session.trusted(found.repo, found.author):
            raise Failure(f"the Base line of {issue.reference} names {found.reference}, no feature issue")
        return branch, found
    return None


def default_of(issues, repo, primary):
    """The default branch of repo: the host's, else origin's in its checkout primary."""
    return issues.session.default_branch(repo) or (default_base(primary, repo)[0] if primary else "")


def held_base(primary, branch):
    """The branch.<branch>.epicycleBase of the repo of primary; None where unset."""
    run = subprocess.run(["git", "config", "--get", f"branch.{branch}.epicycleBase"], cwd=primary,
                         capture_output=True, text=True, env=config.project_env())
    return run.stdout.strip() or None if run.returncode == 0 else None


def base_chain(issues, issue, primary, repo, seen=frozenset(), branch=None):
    """Each base of the feature of issue, or of branch for issue None, a change, in repo, primary its
    checkout or None: the branch its Base line names, else the base the branch holds in primary,
    else the default branch (default_of); then while a base's feature merged, that feature's
    base."""
    seen, current = set(seen) | ({issue.key} if issue else set()), issue
    while True:
        named = base_named(issues, current) if current else None
        if named is None:
            held = held_base(primary, title_branch(current.title) if current else branch) if primary else None
            default = default_of(issues, repo, primary)
            if held is None or held == default:
                yield default
                return
            named = held, issues.feature(held)
        yield named[0]
        merged = merged_base(issues, repo, primary, *named, frozenset(seen))
        if merged is None or merged[1].key in seen:
            return
        seen.add(merged[1].key)
        current = merged[1]


def base_branch(issues, issue, ws, repo, branch=None):
    """The base branch of issue's feature, or of the change branch for issue None, in ws's repo: the
    last of its base_chain."""
    primary = layout.path(ws, repo)
    primary = primary if (primary / ".git").exists() else None
    return list(base_chain(issues, issue, primary, served(ws, repo)[1], branch=branch))[-1]


def with_line(text, pattern, line):
    """text with line, an item, after the list opening it, else ahead of it; text holding a line
    pattern, where given, matches as it is."""
    lines, newline = body.lines_of(text)
    if pattern is not None and any(pattern.fullmatch(lines[index]) for index in body.unfenced(lines)):
        return text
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
        """Writes the Base line naming base, a branch name, into an issue without one: its feature
        issue, or the branch where there is none or a public issue would name a private one."""
        if self.issue is None or self.named:
            return
        try:
            session = self.issues.session
            try:
                found = self.issues.feature(base)
            except Failure:
                found = None
            if found and session.public(self.issue.repo) and not session.public(found.repo):
                print(f"{found.reference} left out of {self.issue.reference}: an issue of a private repo in a "
                      "public issue", flush=True)
                found = None
            text = in_body(found.repo, found.number, self.issue.repo) if found else f"`{base}`"
            if session.edit_body(self.issue.repo, self.issue.number,
                                 lambda held: with_line(held, BASE_LINE, f"- Base: {text}")):
                print(f"{self.issue.reference} Base: {text}", flush=True)
        except provider.HostError as error:
            print(f"{self.issue.reference}: its Base line went unwritten: {error}; add - Base: `{base}`", flush=True)


def epic_of(session, item):
    """The epic, (owner/repo, number), the open milestone holding item names, else the first epic a
    PR's Epic line names (epic.pull_epics); None."""
    named = []
    if item.milestone:
        milestone = next((held for held in session.milestones(item.repo, "open") if held.title == item.milestone),
                         None)
        named = epic.epics_named(milestone.description) if milestone else []
    named = named or epic.pull_epics(session, item)
    return named[0] if named else None


def open_pull(issues, issue, ws, repo, branch, base, head, title=None, make=True):
    """The feature's draft PR of branch, head its head commit, into base in ws's repo, made where
    make and no PR of the repo belongs to issue; None for one that belongs, for the change's PR
    (membership.change_pull) and for an untrusted author's open PR of branch into base, which it
    names. An open change's PR, epc's own included, gains issue's Feature line, or, where that line is
    hidden, issue gains the PR's Change line, whenever the PR opened; it belongs. Prints the PR made.
    issue None: a change's PR, titled by title, made where the branch has none."""
    session, own = issues.session, served(ws, repo)[1]
    pulls = session.head_pulls(own, branch)
    hidden = issue is not None and session.public(own) and not session.public(issue.repo)
    feature = issue and f"- Feature: {in_body(issue.repo, issue.number, own)}"
    lineless = [pull for pull in pulls if membership.feature_named(pull) is None]
    change = membership.change_pull(session, lineless, head)
    if change is not None:
        if issue is not None and change.state in ("open", "draft"):
            # Where the Feature line is hidden, the private issue names the PR.
            if hidden:
                item, line = issue, f"- Change: {in_body(own, change.number, issue.repo)}"

                def edit(text):
                    return text if membership.names_change(text, issue.repo, change) else with_line(text, None, line)
            else:
                item, line = change, feature

                def edit(text):
                    return with_line(text, membership.FEATURE_LINE, line)
            if session.edit_body(item.repo, item.number, edit):
                print(f"{item.reference} {line.removeprefix('- ')}", flush=True)
        return None
    if not make or issue is not None and any(membership.belongs(session, pull, issue) for pull in pulls):
        return None
    held = next((pull for pull in pulls if pull.state in ("open", "draft") and pull.base == base), None)
    if held is not None:
        print(f"{held.reference} pr {held.state} {held.author}: opened by an author without write access; close it "
              "to let epc open the feature's PR", flush=True)
        return None
    if issue is not None:
        title = issue.title[epic.FEATURE_TITLE.match(issue.title).end():].strip()
    title = f"{branch.partition('/')[0]}: {title}"
    lines = [] if hidden or issue is None else [feature, ""]
    found = issue and epic_of(session, issue)
    milestone = next((held for held in session.milestones(own, "open") if found and membership.key(found)
                      in map(membership.key, epic.epics_named(held.description))), None)
    text = "\n".join(lines + [f"## {body.NEEDS_ATTENTION}", "", IDLE])
    pull = session.create_pull(own, branch, base, title, text)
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


def unmerged(primaries, local, pushed, branch, base):
    """Whether branch holds commits outside its base, base(repo), in a repo of local or of pushed,
    each a key of primaries; an unreadable base counts."""
    refs = [(repo, f"refs/heads/{branch}") for repo in local] + [(repo, f"refs/remotes/origin/{branch}")
                                                                  for repo in pushed]
    for repo, ref in refs:
        try:
            if ahead(primaries[repo], base_ref(primaries[repo], repo, base(repo)), ref):
                return True
        except (provider.HostError, Failure):
            return True
    return False


def landings(primary, base, branch):
    """(task, commit, summary) of each Task trailer of base..branch in the repo of primary, oldest
    first; first parents alone, a merged branch's commits being another feature's."""
    log = git("log", "--reverse", "--first-parent", "--no-show-signature",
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


def settled_base(issues, repo, primary, branch, cache):
    """The branch a PR of repo, primary its checkout or None, into branch goes into: branch, or where branch
    gives way, the base of the PR it merged by, repeated. cache: (repo, branch) -> its answer."""
    key, seen = (repo.lower(), branch), {branch}
    if key not in cache:
        current = branch
        while True:
            found = merged_base(issues, repo, primary, current, issues.feature(current))
            if found is None or found[0].base in seen:
                break
            current = found[0].base
            seen.add(current)
        cache[key] = current
    return cache[key]


def retarget(issues, checkouts):
    """Moves each open PR of issues' repos whose base gives way to its settled base; checkouts:
    owner/repo, lowercase -> its primary, a repo without one read from the host alone. Prints each PR moved,
    one of a fork or an untrusted author by its number, kind, state and author alone. Returns the
    failures."""
    session, failed, cache = issues.session, [], {}
    for repo in issues.repos:
        primary = checkouts.get(repo.lower())
        try:
            pulls = session.open_pulls(repo)
        except provider.HostError as error:
            failed.append(f"the open PRs of {repo} went unread: {error}; rerun epc sync")
            continue
        for pull in pulls:
            try:
                base = settled_base(issues, repo, primary, pull.base, cache)
                # A PR of base itself, as one syncing it back, keeps its base.
                if base == pull.base or not pull.fork and pull.head == base:
                    continue
                session.set_base(repo, pull.number, base)
                if pull.fork or not session.trusted(repo, pull.author):
                    print(f"{pull.reference} {'pr (fork)' if pull.fork else 'pr'} {pull.state} {pull.author} "
                          "retargeted", flush=True)
                else:
                    print(f"{pull.reference} retargeted from {pull.base} to {base}", flush=True)
            except (provider.HostError, Failure) as error:
                failed.append(f"{pull.reference}: its base went unmoved: {error}; rerun epc sync")
    return failed


def merged(issues, issue, held):
    """Whether issue's feature has merged: a PR of its branch belonging to it merged in each repo of
    held, the owner/repo of each holding the branch, and in one at least; none open in issues'
    repos. Reads held's repos first, stopping at the first that settles it."""
    session, branch, done = issues.session, title_branch(issue.title), set()
    for repo in sorted(issues.repos, key=lambda repo: repo.lower() not in held):
        pulls = [pull for pull in session.head_pulls(repo, branch) if membership.belongs(session, pull, issue)]
        if any(pull.state in ("open", "draft") for pull in pulls):
            return False
        if any(pull.state == "merged" for pull in pulls):
            done.add(repo.lower())
        elif repo.lower() in held:
            return False
    return bool(done) and held <= done


def close_merged(ws, issues, primaries):
    """Closes as completed, which sets its status Done, each open feature issue of issues' repos
    whose feature merged, held the repos of primaries, {repo: its primary}, holding its branch, and
    whose Needs attention holds no unchecked item; refuses two for one branch. Returns the
    failures."""
    try:
        found = issues.features()
    except provider.HostError as error:
        return [f"the open feature issues went unread: {error}; rerun epc sync"]
    failed, titled = [], {}
    for issue in found:
        titled.setdefault(title_branch(issue.title), []).append(issue)
    for branch, held_issues in titled.items():
        if len(held_issues) > 1:
            try:
                issues.feature(branch)
            except Failure as error:
                failed.append(f"{error}; rerun epc sync")
            continue
        issue = held_issues[0]
        held = {served(ws, repo)[1].lower() for repo, primary in primaries.items()
                if has_ref(primary, f"refs/heads/{branch}") or has_ref(primary, f"refs/remotes/origin/{branch}")}
        try:
            if body.pending(issue.body) or not merged(issues, issue, held):
                continue
        except provider.HostError as error:
            failed.append(f"{issue.reference}: its PRs went unread: {error}; rerun epc sync")
            continue
        try:
            issues.session.close_issue(issue.repo, issue.number)
            print(f"{issue.reference} closed: its PRs merged", flush=True)
        except provider.HostError as error:
            failed.append(f"{issue.reference} stayed open: {error}; rerun epc sync")
    return failed


def sync_features(ws, session, repos, features):
    """For each branch of features, {branch: its open task folders}, among ws's repos session serves,
    repos their owner/repo: on its feature issue, moves its task lines forward, a task a Task trailer
    of <base>..<branch> names done, gaining a line where it has none, an open folder's Planned task
    In progress, and the issue's status In progress once a task started. A branch without an issue
    holding exactly one task, its open folders' and landings' together, is a change; another such
    branch is named as needing its issue, one holding no task only while it holds commits past its
    base. Then, for a feature or a change, open_pull in each repo whose origin holds the branch,
    making the PR where the branch is ahead of its base. Then
    retargets the open PRs of repos and closes each open feature issue of repos whose feature
    merged. The epics' lists are epic.sync_host's, which follows. Returns the failures."""
    from .worktree import MERGE_TASK  # worktree imports this module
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
        bases = {}

        def base(repo):
            if repo not in bases:
                bases[repo] = base_branch(issues, issue, ws, repo, branch)
            return bases[repo]

        try:
            landed = {repo: landings(primaries[repo], base_ref(primaries[repo], repo, base(repo)), branch)
                      for repo in local}
        except (provider.HostError, Failure) as error:
            if issue is None:
                failed.append(f"the base of {branch} went unread: {error}; rerun epc sync")
                continue
            failed.append(f"{issue.reference}: its landed task lines went unwritten: {error}; rerun epc sync")
            landed = {}
        if issue is None:
            count = len(set(tasks) - {MERGE_TASK} | {task for found in landed.values() for task, _, _ in found})
            if count == 0 and not unmerged(primaries, local, pushed, branch, base):
                continue
            if count != 1:
                print(f"epc: {no_issue(branch)} to track its tasks")
                continue
        else:
            moves = [(task, STARTED, started(branch, task), None) for task in tasks]
            moves += [(task, DONE, commit_ref(session, issue, served(ws, repo)[1], commit), title)
                      for repo, found in landed.items() for task, commit, title in found]
            try:
                write(session, issue, moves)
            except provider.HostError as error:
                failed.append(f"{issue.reference}: its task lines went unwritten: {error}; rerun epc sync")
            if moves or any(rank > PLANNED for _, _, rank in task_lines(body.lines_of(issue.body)[0]).values()):
                session.advance(issue, "In progress")
        for repo in pushed:
            primary, ref = primaries[repo], f"refs/remotes/origin/{branch}"
            try:
                make = ahead(primary, base_ref(primary, repo, base(repo)), ref)
                head = git("log", "-1", "--no-show-signature", "--format=%H%n%B", ref, cwd=primary)
                open_pull(issues, issue, ws, repo, branch, base(repo), head=head.partition("\n")[0],
                          title=summary(head.partition("\n")[2]), make=make)
            except (provider.HostError, Failure) as error:
                failed.append(unmade(branch, served(ws, repo)[1], error))
    checkouts = {served(ws, repo)[1].lower(): primary for repo, primary in primaries.items()}
    failed += retarget(issues, checkouts) + close_merged(ws, issues, primaries)
    # A refusal of two issues for one branch comes from each step that reads it: named once.
    return list(dict.fromkeys(failed))
