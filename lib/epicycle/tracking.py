"""The feature issue of a branch in a repo, its task lines, its base and its PR.

A feature is one repo's branch, issue and PR. Its issue is that repo's open issue by a core author,
titled "`<branch>`: summary"; two such issues refuse. The issue's `## Tasks` section
holds a line per task, the status after the line's last `: `; a task <id> reads <repo>#<n>.<k>, <n>
the issue's number:

    - [ ] <id> <title>: Planned
    - [ ] <id> <title>: In progress (`task/<branch>/<repo>-<n>.<k>`)
    - [ ] <id> <title>: Review <r> (`task/<branch>/<repo>-<n>.<k>`)    <r> its task review's rounds
    - [ ] <id> <title>: Blocked by #<m>
    - [x] <id> <title>: <commit>    twelve hex digits
    - ~~<id> <title>~~: Cancelled: <reason>

A task whose <n> names another issue gets no line.
A line moves forward only: Planned (the status Planned, or none), In progress (any other unchecked
status, Review <r> and Blocked by included), done (checked). A struck line, a cancelled task, stays
as it is and counts in the numbering.

A landing in a repo whose branch has no PR of the feature opens a draft PR into the feature's base,
its body `- Closes #<n>`, then `- Epic: #<n>` where the issue has an epic, and `## Needs attention`;
a public repo's PR names no private epic. The host closes the issue at the PR's merge into the
default branch; an older PR names its issue by `- Feature: #<n>`. A base gives way (merged_base)
where its feature merged: a new PR and a feature's worktrees take that feature's base.

With the agents' app, the issue's Owner line, ``- Owner: `<login>` ``, names the bot of the
orchestrator owning the feature (owner): epc worktree add writes it where the issue holds none, and
with --take in place of the line it holds (Based.own).

A patch, a feature of one task, has no issue: its task is <repo>#0.1. Its landing opens its PR,
where membership.patch_pull finds none, titled by the landed commit, and writes no task line;
another task, or <repo>#0.1 again once it landed, needs the issue. Once the issue opens, the
patch's open PR, epc's own included, gains its Closes line, the issue's next task is
<repo>#<n>.1, and <repo>#0.1 gets no line.

Statuses, best effort and silent: a feature issue turns In progress at its first task, its epic
In progress with it (epic.start).

epc sync writes none of it: check_features names each unchecked line of a landed task, branch
holding tasks without its feature issue, pushed branch without a PR, open PR whose base merged, open
issue of a merged PR and PR closed unmerged, with its fix.

Usage: issue_branch(ws, repo, number) for epc worktree add <n>; feature_issue(ws, repo, number) and
       the task lines' reads and render for epc task; check_patch(ws, repo, branch, task) before
       epc task start makes a patch's worktree, start(session, issue, branch, task) after it;
       patch_fix(ws, repo, branch) and landed_patches(ws, repo) for a refusal of a patch's task;
       Based(ws, repos, branch, base, take) before epc worktree add <branch> makes the worktrees,
       then .write(repo, base) and .own(repo) per repo; owner(ws, repo, branch) before a landing's
       push; owned_body(session, item) before each body edit (provider.Session.edit_body);
       land(ws, repo, branch, task, commit, title, opening, rerun) after epc task finish's push;
       check_features(ws, session, repos, features) in epc sync; finish_command(task, branch) for
       each epc task finish a fix names.

Environment: those of epicycle.provider.
"""

import re
import shlex
import subprocess
import sys

from . import agent, body, config, epic, items, layout, membership, provider
from .branches import default_base, has_ref, task_branch
from .layout import TASK
from .workspace import Failure, git

TASKS = "Tasks"
# A task line: its box, its task's name up to a space or a colon, the rest.
LINE = re.compile(r"- \[([ xX])\] ([^\s:]+)(.*)")
# A cancelled task's line, struck through: its task's name, its title, its status.
STRUCK = re.compile(r"- ~~([^\s:~]+)\s*(.*?)~~:\s*(.*)")
BASE_LINE = re.compile(r"\s*-\s+Base:\s*(\S+).*")
OWNER_LINE = re.compile(r"\s*-\s+Owner:\s*`([^`\s]+)`\s*")
TOP_ITEM = re.compile(r"- \S")
# A commit header's summary, after its conventional type and scope.
SUMMARY = re.compile(r"[A-Za-z]+(?:\([^)]*\))?!?: (.+)")
PLANNED, STARTED, DONE, CANCELLED = range(4)
# The fix of a task command for a repo whose origin's host has no provider.
NO_PROVIDER = "epc task takes a repo whose origin is on a host epc supports: GitHub"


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
    return {task: held[:3] for task, held in task_entries(lines).items()}


def task_entries(lines):
    """task -> (its line's index, title, rank, status) of the Tasks section of lines; the first line
    of a task counts."""
    span = body.section(lines, TASKS)
    if span is None:
        return {}
    out = {}
    for index in body.unfenced(lines):
        line = lines[index].rstrip() if span[0] < index < span[1] else ""
        match, struck = LINE.fullmatch(line), STRUCK.fullmatch(line)
        if struck and struck.group(1) not in out:
            out[struck.group(1)] = index, struck.group(2).strip(), CANCELLED, struck.group(3).strip()
        if not match or match.group(2) in out:
            continue
        title, status = title_status(match.group(3))
        rank = DONE if match.group(1) != " " else PLANNED if status in ("", "Planned") else STARTED
        out[match.group(2)] = index, title, rank, status
    return out


def status_of(rank, status):
    """status, a line's, or for an empty one its rank's word: Planned, checked or cancelled."""
    return status or {DONE: "checked", CANCELLED: "cancelled"}.get(rank, "Planned")


def fix_item(ws, issue):
    """issue as a fix's epc command names it: its bare number in a workspace of one repo, else
    <owner>/<repo>#<n>."""
    return str(issue.number) if len(ws.repos) == 1 else issue.reference


def render(task, title, rank, status):
    named = f"{task}{' ' + title if title else ''}"
    if rank == CANCELLED:
        return f"- ~~{named}~~: {status}"
    return f"- [{'x' if rank == DONE else ' '}] {named}: {status}"


def put(text, task, rank, status, title=None):
    """text with the line of task moved forward to rank and status; a task without a line gains
    one where title is given, after the section's last task line, or in place of its empty-section line;
    a body without the Tasks section gains it at its end."""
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
    empty = [index for index in body.unfenced(lines)
             if span[0] < index < span[1] and body.EMPTY.fullmatch(lines[index].strip())]
    if not found and empty:
        lines[empty[0]] = line
        return newline.join(lines)
    if found:
        last = max(index for index, _, _ in found.values())
        while last + 1 < span[1] and lines[last + 1].strip() and lines[last + 1][:1].isspace():
            last += 1
    else:
        last = max(index for index in range(span[0], span[1]) if index == span[0] or lines[index].strip())
    lines[last + 1:last + 1] = ["", line] if last == span[0] else [line]
    return newline.join(lines)


def moved(text, moves):
    """(text with its task lines moved forward, each (task, rank, status, title) in turn, the lines
    moved)."""
    changes = []
    for task, rank, status, title in moves:
        changed = put(text, task, rank, status, title)
        if changed != text:
            changes.append(f"task {task}: {status}")
            text = changed
    return text, changes


def write(session, issue, moves):
    """Moves issue's task lines forward; prints each line moved."""
    edit = items.Edit(None, moved, moves)
    if session.edit_body(issue.repo, issue.number, edit):
        for change in edit.result[0]:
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
        """The open feature issues of the repos, each by a core author."""
        return [issue for repo in self.repos for issue in self.opened(repo)
                if title_branch(issue.title) is not None and self.session.trusted(issue.repo, issue.author)]

    def feature(self, branch, repo):
        """The feature issue of branch in repo, an owner/repo; None for none. Refuses two."""
        found = [issue for issue in self.opened(repo)
                 if title_branch(issue.title) == branch and self.session.trusted(issue.repo, issue.author)]
        if len(found) > 1:
            raise Failure(f"{' and '.join(issue.reference for issue in found)} are each titled for {branch}; "
                          "close all but one")
        return found[0] if found else None


class Unread(Failure):
    """A feature issue the host leaves unread, or whose repo's origin has no provider: reference
    names the issue, reason why it went unread; host: the host failed, so a rerun may read it."""

    def __init__(self, text, reference, reason, host):
        super().__init__(text)
        self.reference, self.reason, self.host = reference, reason, host


def issue_branch(ws, repo, number, bare=True):
    """The branch named by the title of issue number of ws's repo, an open feature issue a
    core author opened; refusals as feature_issue's for epc worktree add."""
    return feature_issue(ws, repo, number, bare)[2]


def feature_issue(ws, repo, number, bare=True, command="worktree add", closed=False, rerun=None):
    """(the session, the Details, the branch its title names) of issue number of ws's repo, an open
    feature issue a core author opened, or a closed one too where closed. Refuses an origin without a
    provider, an issue the host lacks or leaves unread, an item an author outside the core trust level
    opened, a PR, a closed issue and a title naming no branch. bare: the item was a bare number,
    which a fix repeats; else a fix names the repo. command: the epc command a fix names; None for a
    task's issue, which takes no fix of another item. rerun: the command a read that fails names to
    run again; else command's, else the command alone."""
    host, own = served(ws, repo)
    if host is None:
        reason = f"the origin of {repo} is on a host epc has no provider for"
        raise Unread(f"{reason}; " + ("run `epc worktree add <branch>`" if command == "worktree add"
                                      else NO_PROVIDER), f"{repo}#{number}", reason, host=False)
    try:
        session = provider.session_of(host)
        found = session.details(own, number)
        trusted = session.trusted(own, found.author)
    except provider.HostError as error:
        if error.status == 404:
            if command is None:
                raise Failure(f"{own} holds no issue {number}, which a task's id names; run "
                              "`epc task add <n> --title <title>`") from None
            raise Failure(f"{own} holds no issue {number}: name the feature issue, or run "
                          f"`epc {command} <owner>/<repo>#{number}`") from None
        again = rerun or (f"epc {command} {number if bare else f'{own}#{number}'}" if command else None)
        raise Unread(f"{own}#{number} went unread: {error}; run " + (f"`{again}`" if again else "the command")
                     + " again once the host answers", f"{own}#{number}", str(error), host=True) from None
    if not trusted:
        shown = "pr (fork)" if found.fork else found.kind
        raise Failure(f"{found.reference} {shown} {found.state} {found.author}: opened by an author outside the core "
                      "trust level; epc takes no branch from its title")
    if found.kind != "issue":
        named = membership.feature_named(found)
        if command is None:
            raise Failure(f"{found.reference} is a PR; a task names its feature issue")
        if named is not None:
            item = named[1] if bare and named[0].lower() == own.lower() else f"{named[0]}#{named[1]}"
            raise Failure(f"{found.reference} is a PR; run `epc {command} {item}`")
        fix = f"{found.head}" if bare else f"{found.head} --repo {repo}"
        # epc task add takes no --repo: a qualified item's branch is a fix of epc worktree add alone.
        fixable = not found.fork and (bare or command == "worktree add")
        raise Failure(f"{found.reference} is a PR; name its feature issue"
                      + (f", or run `epc {command} {fix}`" if fixable else ""))
    if found.state != "open" and not closed:
        taker = "a feature worktree" if command == "worktree add" else "a task"
        raise Failure(f"{found.reference} is closed; {taker} takes an open feature issue: reopen {found.reference}")
    branch = title_branch(found.title)
    if branch is None:
        raise Failure(f"the title of {found.reference} names no branch; title it \"`<type>/<slug>`: <summary>\"")
    return session, found, branch


class Placeholder(str):
    """A word of a printed command that the user fills in, as <message>: written as it is, where
    finish_command quotes every other word."""


BRANCH, MESSAGE, SECTIONS = Placeholder("<branch>"), Placeholder("<message>"), Placeholder("<sections>")


def no_issue(branch, repo):
    return f"{branch} has no feature issue in {repo}; open one titled \"`{branch}`: <summary>\""


def patch_task(repo):
    """The task of a patch, a feature without an issue, in repo, a repo's name in the workspace."""
    return f"{repo}#0.1"


def unread(branch, error, then):
    """The line of a failure to find branch's feature issue: a refusal as it stands, a host
    failure named; then: its next step."""
    if isinstance(error, provider.HostError):
        return f"epc: the feature issue of {branch} went unread: {error}; {then}"
    return f"{error}; {then}"


def unwritten(issue, task, error, rerun):
    """The line of task's line left unwritten; none for a refused write, which epc names on stderr."""
    if str(error) in agent.REFUSED:
        return
    print(f"{issue.reference}: task {task}'s line went unwritten: {error}; run `{rerun}` again")
    sys.stdout.flush()


def patch_landed(issues, ws, repo, branch):
    """Whether a Task trailer of the patch's task lies on branch past its base in ws's repo; a
    primary checkout, branch or base absent or unread counts as none."""
    primary = layout.path(ws, repo)
    if not (primary / ".git").exists() or not has_ref(primary, f"refs/heads/{branch}"):
        return False
    try:
        base = base_ref(primary, repo, base_branch(issues, None, ws, repo, branch))
        return any(task == patch_task(repo) for task, _, _ in landings(primary, base, branch))
    except (provider.HostError, Failure):
        return False


def landed_patches(ws, repo):
    """(each local branch of ws's repo, task branches aside, where <repo>#0.1 landed and no open
    feature issue names it; (branch, its feature issue) of each one an open feature issue names);
    none for an origin without a provider, a primary checkout absent or a host failure."""
    host, own = served(ws, repo)
    primary = layout.path(ws, repo)
    if host is None or not (primary / ".git").exists():
        return [], []
    patches, features = [], []
    try:
        issues = Issues(provider.session_of(host), [own])
        for head in git("for-each-ref", "--format=%(refname:short)", "refs/heads/", cwd=primary).split():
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


def patch_fix(ws, repo, branch=None, landed=None, held=None):
    """The steps giving the patch on branch of ws's repo a feature issue, read from its state: its task
    folder held, its landing of <repo>#0.1, else its start. landed and held: whether its task landed
    and whether a task folder holds it, None to read them; a host failure reads no PR, nothing
    landed. Without branch, <branch> stands for it."""
    task, add = patch_task(repo), "epc plan add <epic> --pr "
    named = shlex.quote(branch) if branch is not None else "<branch>"
    pull = None
    if branch is not None:
        held = (layout.path(ws, repo, branch, task) / ".git").exists() if held is None else held
        host, own = served(ws, repo)
        try:
            session = provider.session_of(host) if host is not None else None
            if session is not None:
                pull = next((pull for pull in reversed(session.head_pulls(own, branch))
                             if session.trusted_open(pull) and membership.feature_named(pull) is None), None)
            if landed is None and not held:
                landed = session is not None and patch_landed(Issues(session, [own]), ws, repo, branch)
        except provider.HostError:
            landed = landed or False
    pr = fix_item(ws, pull) if pull is not None else "<pr>"
    if held:
        landing = finish_command(task, branch or BRANCH, MESSAGE, sections=None if pull is not None else SECTIONS)
        return f"run `{landing}`, then `{add}{pr}`"
    if landed:
        opened = "" if pull is not None or branch is None else \
            f"`{finish_command(task, branch)}`, then "
        return f"run {opened}`{add}{pr}`"
    start = f"run `epc task start {task} {named}`, or `epc plan add <epic> <file>`"
    if branch is None:
        return f"where {task} landed, run `{add}<pr>`; else {start}"
    return start


def check_patch(ws, repo, branch, task):
    """Refuses to start task, a patch's task <repo>#0.<k>, on branch of ws's repo where branch has a
    feature issue, <repo>#0.1 landed on branch, or the task is other than <repo>#0.1. A host
    failure warns."""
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
        held = [named for named, (_, _, rank, status) in task_entries(body.lines_of(issue.body)[0]).items()
                if rank in (PLANNED, STARTED) and not status.startswith("Blocked by ") and of_repo(named, repo)
                and of_issue(issue, named)]
        listed = f"start one of its open tasks, {', '.join(held)}, or add one" if held else "add its task"
        raise Failure(f"{branch} has the feature issue {issue.reference}; {listed}: run "
                      f"`epc task add {fix_item(ws, issue)} --title <title>`")
    if patch_landed(issues, ws, repo, branch):
        raise Failure(f"{patch_task(repo)} of {branch} landed; for a second task, "
                      f"{patch_fix(ws, repo, branch, landed=True, held=False)}")
    if task != patch_task(repo):
        raise Failure(f"{branch} has no feature issue in {own}, so its one task is {patch_task(repo)}; "
                      f"{patch_fix(ws, repo, branch, landed=False)}")


def start(session, issue, branch, task):
    """Moves the line of task on issue In progress on branch, and issue's status; a host failure
    warns, and Owned, another bot's feature, raises."""
    try:
        write(session, issue, [(task, STARTED, started(branch, task), None)])
    except provider.HostError as error:
        unwritten(issue, task, error, f"epc task start {task}")
    progress(session, issue)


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


def land(ws, repo, branch, task, commit, title, opening, rerun):
    """Checks the line of task on the feature issue of branch in ws's repo with commit, the branch's
    head, a task without a line gaining one, title its title; then opens the feature's PR where none
    belongs to it (open_pull), refreshing the lists of the issue's epic. A patch's task opens the
    patch's PR alone, titled by title, its body and epic as opening gives them. A failure warns,
    naming rerun, the epc task finish redoing it, or the epc epic refresh of the lists alone; Owned,
    another bot's feature, warns as it is."""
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
    try:
        if issue is not None and of_issue(issue, task):
            write(session, issue, [(task, DONE, commit[:12], title)])
        elif issue is not None and not is_patch(task):
            print(skipped(issue, task), flush=True)
    except provider.HostError as error:
        unwritten(issue, task, error, rerun)
    except Owned as error:
        print(f"epc: {error}", flush=True)
    try:
        pull = open_pull(issues, issue, ws, repo, branch, base_branch(issues, issue, ws, repo, branch),
                         head=commit, title=title, opening=opening)
        found = pull and (epic_of(session, issue) if issue is not None else opening and opening.epic)
    except Owned as error:
        print(f"epc: {error}", flush=True)
        return
    except (provider.HostError, Failure) as error:
        print(f"epc: the PR of {branch} in {own} went unmade: {error}; run `{rerun}` again", flush=True)
        return
    if found:
        try:
            epic.refresh(session, *found, issues.repos)
        except epic.Misdirected as error:
            print(error, flush=True)
        except (provider.HostError, items.Failure) as error:
            print(f"{found[0]}#{found[1]}: its lists went unwritten: {error}; run "
                  f"`epc epic refresh {found[0]}#{found[1]}`", flush=True)


def merged_base(issues, repo, primary, branch, issue, seen=frozenset()):
    """(the newest merged PR by which base branch of repo, primary its checkout or None, gives way,
    its feature issue: issue, or for None the feature issue of branch its Closes or Feature line
    names); None while a core author's PR of branch is open or where no such PR merged. The PR: of the
    repo's own branch, a writer's push; its line naming the issue, of repo, or, with no line, opened no
    earlier than the issue and merged into the default branch or a base of the issue's base_chain. A
    PR made before the kit wrote the line counts for an issue open or named by a Base line: a PR on a
    base whose issue closed keeps its base. seen: the issue keys whose chains are being read."""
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

        def chain():
            return () if found.key in seen else base_chain(issues, found, primary, repo, seen)

        if ((named is not None and membership.key(named) == found.key)
                or (named is None and pull.created >= found.created
                    and (pull.base == default or pull.base in chain()))):
            return pull, found
    return None


def named_feature(session, named, branch):
    """A core author's feature issue of branch named, an (owner/repo, number); None for any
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
    branch named takes its open feature issue in issue's repo. Refuses an issue named of another
    repo or that is no feature issue."""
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
            raise Failure(f"the Base line of {issue.reference} names {match.group(1)}, an issue of another repo; "
                          f"name a branch or an issue of {issue.repo}")
        found = issues.session.details(*ref)
        branch = title_branch(found.title)
        if found.kind != "issue" or branch is None or not issues.session.trusted(found.repo, found.author):
            raise Failure(f"the Base line of {issue.reference} names {found.reference}, no feature issue")
        return branch, found
    return None


def owner(ws, repo, branch):
    """The login the Owner line of branch's feature issue in ws's repo names; None for no issue, no line
    or an origin without a provider. Raises provider.HostError for a host failure, Failure for two
    issues."""
    host, own = served(ws, repo)
    if host is None:
        return None
    issue = Issues(provider.session_of(host), [own]).feature(branch, own)
    return None if issue is None else owner_of(issue.body)


def owner_of(text):
    """The login the Owner line of the body text names; None without one."""
    lines = body.lines_of(text)[0]
    return next((match.group(1) for match in (OWNER_LINE.fullmatch(lines[index]) for index in body.unfenced(lines))
                 if match), None)


def other_owner(session, text):
    """The login the Owner line of the body text names where, with the agents' app, it names another bot
    than the agents'; None. Raises provider.HostError where the agents' bot goes unread."""
    held = owner_of(text)
    if held is None or not session.app():
        return None
    return held if held.lower() != session.tokens.bot().lower() else None


def with_owner(text, login):
    """text with its Owner line naming login: in place of the line it holds, else after the list opening
    it, its Base line among them, as with_line puts it; a closing newline stays."""
    lines, newline = body.lines_of(text)
    line = f"- Owner: `{login}`"
    held = next((index for index in body.unfenced(lines) if OWNER_LINE.fullmatch(lines[index])), None)
    if held is not None:
        lines[held] = line
        return newline.join(lines)
    out = with_line(text, OWNER_LINE, line)
    return out + newline if text.endswith(newline) and not out.endswith(newline) else out


def with_base(text, line):
    """text with line, a Base line, as with_line puts it, ahead of an Owner line text holds."""
    lines, newline = body.lines_of(text)
    free = body.unfenced(lines)
    held = next((index for index in free if OWNER_LINE.fullmatch(lines[index])), None)
    if held is None or any(BASE_LINE.fullmatch(lines[index]) for index in free):
        return with_line(text, BASE_LINE, line)
    lines.insert(held, line)
    return newline.join(lines)


def owned_elsewhere(held, branch):
    """The refusal of branch, whose feature issue's Owner line names held, another bot."""
    return (f"{branch} is owned by {held}, its feature issue's Owner line says; leave the branch, or at the "
            f"user's word run `epc worktree add {shlex.quote(branch)} --take`")


class Owned(items.Failure):
    """The refusal of a write of a body another bot owns (owned_body), printed as it is."""


def owned_after(failed):
    """Prints each of failed, the failures gathered before Owned stops a command, as an epc: line, so
    the refusal stands alone."""
    for failure in failed:
        print(f"epc: {failure}", flush=True)


def owned_body(session, item):
    """The refusal of a write of item's body, Details, where with the agents' app another bot owns it:
    a feature issue whose Owner line names another bot, or a PR whose Closes or Feature line names one by
    a core author; None."""
    if not session.app():
        return None
    if item.kind == "pr":
        item = pull_feature(session, item)
        if item is None:
            return None
    branch = title_branch(item.title)
    held = other_owner(session, item.body) if branch else None
    return owned_elsewhere(held, branch) if held else None


def pull_feature(session, pull):
    """The feature issue, Details, the PR pull's Closes or Feature line names, by a core author; None for
    no line, a gone item and any other item."""
    named = membership.feature_named(pull)
    if named is None:
        return None
    try:
        found = session.details(*named)
    except provider.HostError as error:
        if error.status not in epic.GONE:
            raise
        return None
    if found.kind != "issue" or title_branch(found.title) is None or not session.trusted(found.repo, found.author):
        return None
    return found


def default_of(issues, repo, primary):
    """The default branch of repo: the host's, else origin's in its checkout primary."""
    return issues.session.default_branch(repo) or (default_base(primary, repo)[0] if primary else "")


def held_base(primary, branch):
    """The branch.<branch>.epicycleBase of the repo of primary; None where unset."""
    run = subprocess.run(["git", "config", "--get", f"branch.{branch}.epicycleBase"], cwd=primary,
                         capture_output=True, text=True, env=config.project_env())
    return run.stdout.strip() or None if run.returncode == 0 else None


def base_chain(issues, issue, primary, repo, seen=frozenset(), branch=None):
    """Each base of the feature of issue, or of branch for issue None, a patch, in repo, primary its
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
            named = held, issues.feature(held, repo)
        yield named[0]
        merged = merged_base(issues, repo, primary, *named, frozenset(seen))
        if merged is None or merged[1].key in seen:
            return
        seen.add(merged[1].key)
        current = merged[1]


def base_branch(issues, issue, ws, repo, branch=None):
    """The base branch of issue's feature, or of the patch branch for issue None, in ws's repo: the
    last of its base_chain."""
    primary = layout.path(ws, repo)
    primary = primary if (primary / ".git").exists() else None
    return list(base_chain(issues, issue, primary, served(ws, repo)[1], branch=branch))[-1]


def with_line(text, pattern, line, first=False):
    """text with line, an item, after the list opening it, or where first ahead of that list, else
    ahead of the text; text holding a line pattern matches, its opening line where first, as it is."""
    lines, newline = body.lines_of(text)
    scanned = [0] if first else body.unfenced(lines)
    if any(pattern.fullmatch(lines[index]) for index in scanned):
        return text
    if lines and TOP_ITEM.match(lines[0]):
        end = 0 if first else next((index for index, held in enumerate(lines) if not TOP_ITEM.match(held)), len(lines))
        return newline.join(lines[:end] + [line] + lines[end:])
    kept = body.trimmed(lines)
    return newline.join([line] + ([""] + kept if kept else []))


def epic_line(session, repo, epic):
    """[the line `- Epic: <ref>` naming epic, an (owner/repo, number), for a PR of repo]; none for no
    epic and for a private epic of a public repo."""
    if epic is None:
        return []
    if epic[0].lower() == repo.lower():
        return [f"- Epic: #{epic[1]}"]
    if session.public(repo) and not session.public(epic[0]):
        return []
    return [f"- Epic: {epic[0]}#{epic[1]}"]


class Based:
    """The feature's base and owner of epc worktree add <branch>, with --take where take, from each
    repo's issue, read before the worktrees: bases, repo -> the base its issue's Base line gives; a
    base differing from it refused. With the agents' app, owners, repo -> (the login its issue's Owner
    line names or None, the agents' bot). A host failure warns; Owned, another bot's feature, raises."""

    def __init__(self, ws, repos, branch, base, take=False):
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
                    self.owners[repo] = owner_of(issue.body), issues.session.tokens.bot()
            except provider.HostError as error:
                owned = f"; its Owner line went unread and unwritten: run `{self.rerun(repo)}` again" \
                    if not take and agent.has_app(ws.root) else ""
                print(unread(branch, error, f"its base stays local{owned}"), flush=True)
                self.bases.pop(repo, None)
                self.unread[repo] = error
                continue
            self.found[repo] = issues, issue, named

    def rerun(self, repo):
        """The epc worktree add of repo again."""
        named = ["--repo", repo] if len(self.ws.repos) > 1 else []
        return shlex.join(["epc", "worktree", "add", self.branch, *named, *(["--take"] if self.take else [])])

    def refusal(self, repo, base):
        """The refusal of base, a branch name, for repo; None for the issue's base or none."""
        found = self.bases.get(repo)
        if found is not None and found != base:
            return f"the base of {self.found[repo][1].reference} is {found}; pass --base {found}"
        return None

    def other(self, repo):
        """The login repo's Owner line names where it names another bot than the agents'; None."""
        held, bot = self.owners.get(repo, (None, None))
        return held if held is not None and held.lower() != bot.lower() else None

    def write(self, repo, base):
        """Writes the Base line naming base, a branch name, into repo's issue without one: base's
        feature issue in repo, or the branch where there is none; with take into another bot's feature.
        A host failure warns; without take, another bot's feature raises Owned."""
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
            if issues.session.edit_body(issue.repo, issue.number, lambda held: with_base(held, line),
                                        claim=self.take):
                print(f"{issue.reference} Base: {text}", flush=True)
        except provider.HostError as error:
            print(f"{issue.reference}: its Base line went unwritten: {error}; add - Base: `{base}`", flush=True)

    def own(self, repo):
        """With the agents' app, writes the Owner line naming its bot into repo's issue: where the issue
        holds none, or with take in place of the line it holds, then reads the issue again. Returns the
        failures: with take, an Owner line naming another bot after the write, an issue unread or a
        write failed; else a failed write warns, and another bot's line raises Owned."""
        take, rerun = self.take, self.rerun(repo)
        if take and repo in self.unread and agent.has_app(self.ws.root):
            return [f"the Owner line of {self.branch} in {repo} went unwritten: {self.unread[repo]}; run `{rerun}` again"]
        if repo not in self.owners:
            return []
        issues, issue, _ = self.found[repo]
        session, bot = issues.session, self.owners[repo][1]
        seen = []

        def edit(held):
            seen[:] = [owner_of(held)]
            return with_owner(held, bot) if take or seen[0] is None else held

        try:
            if session.edit_body(issue.repo, issue.number, edit, claim=True) and (take or seen[0] is None):
                print(f"{issue.reference} Owner: {bot}", flush=True)
            if not take:
                if seen and seen[0] is not None and seen[0].lower() != bot.lower():
                    raise Owned(owned_elsewhere(seen[0], self.branch))
                return []
            held = owner_of(session.details(issue.repo, issue.number).body)
        except provider.HostError as error:
            failed = f"{issue.reference}: its Owner line went unwritten: {error}; run `{rerun}` again"
            if take:
                return [failed]
            print(failed, flush=True)
            return []
        if held is None:
            return [f"{issue.reference} holds no Owner line after the take's write; run `{rerun}` again"]
        if held.lower() != bot.lower():
            return [f"{held} took {self.branch} after this take's write, the Owner line of {issue.reference} says; "
                    f"leave the branch, or at the user's word run `{rerun}` again"]
        return []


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


def open_pull(issues, issue, ws, repo, branch, base, head, title=None, opening=None):
    """The feature's draft PR of branch, head its head commit, into base in ws's repo, issue's repo,
    made where no PR of the repo belongs to issue; None for one that belongs, for the
    patch's PR (membership.patch_pull) and for an open PR of branch into base by an author outside the core trust level,
    which it names. An open patch's PR, epc's own included, gains issue's Closes line; it belongs.
    Prints the PR made, in the open milestone of its repo naming its epic. issue None: a patch's PR,
    titled by title, made where the branch has none; opening, an Opening, gives its epic and
    sections."""
    session, own = issues.session, served(ws, repo)[1]
    pulls = session.head_pulls(own, branch)
    lineless = [pull for pull in pulls if membership.feature_named(pull) is None]
    patch = membership.patch_pull(session, lineless, head)
    if patch is not None:
        if issue is not None and patch.state in ("open", "draft"):
            line = f"- Closes #{issue.number}"
            if session.edit_body(own, patch.number,
                                 lambda text: with_line(text, membership.CLOSES_LINE, line, first=True)):
                print(f"{patch.reference} Closes #{issue.number}", flush=True)
        return None
    if issue is not None and any(membership.belongs(session, pull, issue) for pull in pulls):
        return None
    held = next((pull for pull in pulls if pull.state in ("open", "draft") and pull.base == base), None)
    if held is not None:
        print(f"{held.reference} pr {held.state} {held.author}: opened by an author outside the core "
              "trust level; close it to let epc open the feature's PR", flush=True)
        return None
    if issue is not None:
        title = issue.title[epic.FEATURE_TITLE.match(issue.title).end():].strip()
    title = f"{branch.partition('/')[0]}: {title}"
    found = epic_of(session, issue) if issue is not None else opening and opening.epic
    lines = [*([f"- Closes #{issue.number}"] if issue is not None else []), *epic_line(session, own, found)]
    milestone = next((held for held in session.milestones(own, "open")
                      if found and membership.key(found) in map(membership.key, epic.epics_named(held.description))),
                     None)
    text = "\n".join([*lines, *([""] if lines else []), f"## {body.NEEDS_ATTENTION}", "", body.EMPTY_NEEDS])
    pull = session.create_pull(own, branch, base, title,
                               opening.sections(text) if issue is None and opening is not None else text)
    print(f"{pull.reference} opened: {'draft ' if pull.state == 'draft' else ''}PR of {branch} into {base}")
    if milestone is not None:
        try:
            session.set_milestone(own, pull.number, milestone.number)
        except provider.HostError as error:
            print(f"{pull.reference}: its milestone went unset: {error}; set it to {milestone.title}")
    sys.stdout.flush()
    return pull


class Opening:
    """The body of a patch's PR its landing opens: epic, (owner/repo, number) or None, names its Epic
    line; sections, an items.Sections, writes its sections; given, the --epic text or None."""

    def __init__(self, epic, sections, given=None):
        self.epic, self.sections, self.given = epic, sections, given


def ahead(primary, base, ref):
    """Whether ref holds commits outside base in the repo of primary."""
    return git("rev-list", "-1", ref, "--not", base, cwd=primary) != ""


def landings(primary, base, branch, head=None):
    """(task, commit, summary) of each Task trailer of base..branch, or base..head where given, in the
    repo of primary of the task id's form, oldest first; first parents alone, a merged branch's
    commits being another feature's. base: a ref, or a list of refs whose commits stay out."""
    bases = [base] if isinstance(base, str) else base
    log = git("log", "--reverse", "--first-parent", "--no-show-signature",
              "--format=%H%x00%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
              head or f"refs/heads/{branch}", "--not", *bases, cwd=primary)
    out = []
    for entry in log.split("\x02"):
        commit, _, rest = entry.strip("\n").partition("\x00")
        tasks, _, subject = rest.partition("\x00")
        out += [(task.strip(), commit, summary(subject)) for task in tasks.split(",") if TASK.fullmatch(task.strip())]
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
            found = merged_base(issues, repo, primary, current, issues.feature(current, repo))
            if found is None or found[0].base in seen:
                break
            current = found[0].base
            seen.add(current)
        cache[key] = current
    return cache[key]


def check_bases(issues, checkouts):
    """Names each open PR of issues' repos whose base gives way, with its settled base; checkouts:
    owner/repo, lowercase -> its primary, a repo without one read from the host alone. A PR of a fork
    or an author outside the core trust level goes by its number, kind, state and author alone. Returns the failures."""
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
                failed.append(f"{pull.reference}: its base went unread: {error}; run `epc sync` again")
                continue
            # A PR of base itself, as one syncing it back, keeps its base.
            if base == pull.base or not pull.fork and pull.head == base:
                continue
            named = f"{pull.reference} {'pr (fork)' if pull.fork else 'pr'} {pull.state} {pull.author}" \
                if pull.fork or not session.trusted(repo, pull.author) else pull.reference
            print(f"{named}: its base {pull.base} merged; run "
                  f"`gh pr edit {pull.number} -R {repo} --base {base}`", flush=True)
    return failed


def merged(issues, issue):
    """Whether issue's feature has merged: a PR of its branch in its repo belonging to it merged,
    none open."""
    session = issues.session
    pulls = [pull for pull in session.head_pulls(issue.repo, title_branch(issue.title))
             if membership.belongs(session, pull, issue)]
    return (not any(pull.state in ("open", "draft") for pull in pulls)
            and any(pull.state == "merged" for pull in pulls))


def check_open(issues):
    """Names each open feature issue of issues' repos whose feature merged and whose Needs attention
    holds no unchecked item, the host having left it open; refuses two for one branch in one repo.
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
        print(f"{issue.reference} is open and its PR merged; run `gh issue close {issue.number} -R {issue.repo}`",
              flush=True)
    return failed


def closed_pull(session, repo, branch, issue=None):
    """The newest PR of branch in repo by a core author, one belonging to issue where given, where it closed
    unmerged and none is open; None for none."""
    pulls = [pull for pull in session.head_pulls(repo, branch) if session.trusted(pull.repo, pull.author)
             and (issue is None or membership.belongs(session, pull, issue))]
    if not pulls or pulls[-1].state != "closed" or any(pull.state in ("open", "draft") for pull in pulls):
        return None
    return pulls[-1]


def check_features(ws, session, repos, features):
    """Reads, writing nothing, each feature of features, {branch: its open task folders}, in each of
    ws's repos session serves holding its branch, repos their owner/repo: its task lines against its
    open folders and landings, its PR against origin's branch; a branch without the issue in the repo
    is a patch (check_patch_branch). Then the bases of the open PRs of repos and the open feature
    issues of repos whose feature merged. Prints each mismatch with its fix, a line opening with its
    item or branch, where an `epc:` line reports local work; returns the failures."""
    failed, issues = [], Issues(session, repos)
    primaries = {repo: layout.path(ws, repo) for repo in ws.repos
                 if served(ws, repo)[0] is session.host and (layout.path(ws, repo) / ".git").is_dir()}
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
    # A refusal of two issues for one branch comes from each step that reads it: named once.
    return list(dict.fromkeys(failed))


def of_repo(task, repo):
    """Whether task's id names repo, a repo's name in the workspace."""
    match = TASK.fullmatch(task)
    return match is not None and match.group("repo") == repo


def of_issue(issue, task):
    """Whether task's id names issue's number."""
    return layout.task_issue(task) == issue.number


def is_patch(task):
    """Whether task's id is a patch's, <repo>#0.<k>, which gets no line once the issue opens."""
    return layout.task_issue(task) == 0


def skipped(issue, task, repo=None):
    """The line naming task, skipped for naming another issue than issue; repo: the repo of its open
    task folder, which adds the fix."""
    line = f"{issue.reference}: no line for the task {task}, which names issue #{layout.task_issue(task)}"
    return line if repo is None else (f"{line}; remove its task folder and add the task as "
                                      f"{repo}#{issue.number}.{next_k(issue, repo)}")


def next_k(issue, repo):
    """The k after the largest of the <repo>#<n>.<k> task lines of issue, n its number; 1 for none."""
    return next_number(issue.body, repo, issue.number)


def next_number(text, repo, number):
    """The k after the largest of the <repo>#<number>.<k> task lines of the body text, struck ones
    included; 1 for none."""
    prefix = f"{repo}#{number}."
    return 1 + max((int(task[len(prefix):]) for task in task_lines(body.lines_of(text)[0])
                    if task.startswith(prefix) and task[len(prefix):].isdecimal()), default=0)


def finish_command(task, branch=None, message=None, sections=SECTIONS, epic=None):
    """The epc task finish of task, on branch, with -m message, and for a patch's task --file sections
    and --epic epic, each where given; each word quoted for the shell, a Placeholder as it is."""
    patch = TASK.fullmatch(task) is not None and is_patch(task)
    words = [*([branch] if branch else []), *(["-m", message] if message else []),
             *(["--file", sections] if patch and sections else []), *(["--epic", epic] if patch and epic else [])]
    return " ".join(["epc task finish", task, *(word if isinstance(word, Placeholder) else shlex.quote(word)
                                                for word in words)])


def check_feature(issues, issue, ws, repo, branch, tasks, local):
    """check_features' reads for issue, the feature of branch in ws's repo: a line Planned beside its
    open task folder, tasks those of the repo; then a landed task's line unchecked and its PR
    (check_pull), local whether the repo holds the branch, and its PR closed unmerged (check_closed).
    Returns the failures."""
    primary = layout.path(ws, repo)
    try:
        base = base_branch(issues, issue, ws, repo)
        ref = base_ref(primary, repo, base)
        landed = [(task, commit) for task, commit, _ in (landings(primary, ref, branch) if local else [])
                  if of_repo(task, repo)]
    except (provider.HostError, Failure) as error:
        return [f"{issue.reference}: its task lines went unread: {error}; run `epc sync` again"]
    entries = task_entries(body.lines_of(issue.body)[0])
    for task in tasks:
        held = entries.get(task)
        if of_issue(issue, task) and (held is None or held[2] == PLANNED):
            print(f"{issue.reference}: task {task} has its task folder and its line reads "
                  f"{status_of(*held[2:]) if held else 'nothing'}; run `epc task start {task}`", flush=True)
        elif not of_issue(issue, task) and not is_patch(task):
            print(skipped(issue, task, repo), flush=True)
    unchecked = []
    for task, commit in landed:
        held = entries.get(task)
        if of_issue(issue, task) and (held is None or held[2] < DONE):
            unchecked.append((task, commit))
        elif not of_issue(issue, task) and not is_patch(task):
            print(skipped(issue, task), flush=True)
    return (check_pull(issues, issue, ws, repo, branch, ref, unchecked)
            + check_closed(issues, issue, ws, repo, branch))


def check_patch_branch(issues, ws, repo, branch, tasks, local):
    """check_features' reads for branch without a feature issue in ws's repo, tasks the repo's open
    task folders, local whether the repo holds the branch: a branch whose tasks, its folders' and
    landings' together, are the patch's task alone is a patch, its PR read; one holding a task of a
    numbered issue, closed or naming another branch, gets an `epc:` line naming each such issue to
    reopen or retitle, then `epc sync`'s kept line to follow; one holding only a patch's tasks
    is a mismatch naming its issue to open; one holding no task gets that line as an `epc:` line
    only while the repo holds the branch with commits past its base: a branch origin alone holds,
    as an ended feature's, stays silent. Returns the failures."""
    primary = layout.path(ws, repo)
    try:
        ref = base_ref(primary, repo, base_branch(issues, None, ws, repo, branch))
        held = set(tasks) | {task for task, _, _ in (landings(primary, ref, branch) if local else [])
                             if of_repo(task, repo)}
        if not held and not (local and ahead(primary, ref, f"refs/heads/{branch}")):
            return []
    except (provider.HostError, Failure) as error:
        return [f"the base of {branch} in {repo} went unread: {error}; run `epc sync` again"]
    if held != {patch_task(repo)}:
        own = served(ws, repo)[1]
        numbered = sorted({layout.task_issue(task) for task in held} - {0})
        if numbered:
            print(f"epc: {branch} holds tasks of {', '.join(f'{own}#{number}' for number in numbered)}, closed or "
                  f"naming another branch; reopen or retitle {'the issue' if len(numbered) == 1 else 'the issues'}, then "
                  f"follow its kept line", flush=True)
        else:
            print(f"{'' if held else 'epc: '}{no_issue(branch, own)}", flush=True)
        return []
    return check_pull(issues, None, ws, repo, branch, ref) + check_closed(issues, None, ws, repo, branch)


def check_pull(issues, issue, ws, repo, branch, base, unchecked=()):
    """Names each task of unchecked, (task, commit) pairs, oldest first, of issue's landed tasks whose
    lines are unchecked, and the branch origin holds in ws's repo past base, a ref, with a landed task
    and no PR of issue's feature, or of the patch for None, each with its epc task finish; the newest
    unchecked task names both in one line. Returns the failures."""
    failed, last = missing_pull(issues, issue, ws, repo, branch, base)
    own = served(ws, repo)[1]
    if last is not None and unchecked:
        last = unchecked[-1][0]
    for task, commit in unchecked:
        missing = f", and {branch} of {own} has no PR" if task == last else ""
        print(f"{issue.reference}: task {task} landed as {commit[:12]} and its line is unchecked{missing}; "
              f"run `{finish_command(task, branch)}`", flush=True)
    if last is not None and last not in dict(unchecked):
        print(f"{branch} of {own} has no PR; run `{finish_command(last, branch)}`", flush=True)
    return failed


def missing_pull(issues, issue, ws, repo, branch, base):
    """(the failures, the last landed task of the branch origin holds in ws's repo past base, a ref,
    without a PR of issue's feature, or of the patch for None, else None); names an open PR of
    branch by an author outside the core trust level, which stops epc's, with its fix."""
    session, primary, own = issues.session, layout.path(ws, repo), served(ws, repo)[1]
    ref = f"refs/remotes/origin/{branch}"
    if not has_ref(primary, ref):
        return [], None
    try:
        if not ahead(primary, base, ref):
            return [], None
        pulls = session.head_pulls(own, branch)
        lineless = [pull for pull in pulls if membership.feature_named(pull) is None]
        if membership.patch_pull(session, lineless, git("rev-parse", ref, cwd=primary)) is not None or (
                issue is not None and any(membership.belongs(session, pull, issue) for pull in pulls)):
            return [], None
        tasks = [task for task, _, _ in landings(primary, base, branch, head=ref) if of_repo(task, repo)]
    except (provider.HostError, Failure) as error:
        return [f"the PRs of {branch} in {own} went unread: {error}; run `epc sync` again"], None
    held = next((pull for pull in pulls if pull.state in ("open", "draft") and not session.trusted_open(pull)), None)
    if held is not None:
        print(f"{held.reference} pr {held.state} {held.author}: opened by an author outside the core "
              "trust level; close it to let epc open the feature's PR", flush=True)
        return [], None
    return [], tasks[-1] if tasks else None


def check_closed(issues, issue, ws, repo, branch):
    """Names the PR of branch in ws's repo closed unmerged, with the feature's worktree and the fixes:
    issue's, else the patch's. Returns the failures."""
    own = served(ws, repo)[1]
    try:
        pull = closed_pull(issues.session, own, branch, issue)
    except provider.HostError as error:
        return [f"the PRs of {branch} in {own} went unread: {error}; run `epc sync` again"]
    if pull is None:
        return []
    item = fix_item(ws, issue) if issue is not None else None
    fixes = (f"; or run `epc worktree remove {shlex.quote(branch)}`, then `epc plan move {item} --backlog`; "
             f"or run `epc plan cancel {item} --reason <text>`" if issue is not None
             else f", or `epc task cancel {patch_task(repo)} {shlex.quote(branch)} --reason <text>`")
    print(f"{pull.reference}, the PR of {branch}, closed unmerged; its worktree {layout.path(ws, repo, branch)}: "
          f"run `gh pr reopen {pull.number} -R {own}`{fixes}", flush=True)
    return []
