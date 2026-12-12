"""epc task add, edit, block, unblock, start, finish and cancel: a task's line under `## Tasks` of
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
given branch starts it where the issue goes unread, warning. Finish lands it (worktree.land_task).
Cancel drops its task worktree and branch (worktree.discard), then strikes its line
`- ~~<task> <title>~~: Cancelled: <reason>`. A patch's task, <repo>#0.1, has no issue: its branch is
given, else read from its one task folder; its cancel comments the reason on its PR closed unmerged
and drops the patch's worktrees and branches with the task's.

Usage: epc task add (<item> | <branch>) [--after <task>] --title <title> [--file <section>]
       epc task edit <task> [--title <title>] [--file <section>]
       epc task block <task> <item>
       epc task unblock <task>
       epc task start <task> [<feature branch>]
       epc task finish <task> [<branch>] -m <message>
       epc task cancel <task> [<branch>] --reason <text>

Environment: those of epicycle.provider.
"""

import re
import shlex
import sys
from pathlib import Path


from . import body, config, launcher, layout, membership, provider, tracking, worktree
from .branches import has_ref, task_branch
from .workspace import Failure, git
from .worktree import chosen_repos, item_of, item_repo, task_repo_named

# A task section's heading: its task, its title.
HEADING = re.compile(r"##\s+([^\s:]+#\d+\.\d+)(?:\s+(.*?))?\s*")
BLOCKED = "Blocked by "
CANCELLED = "Cancelled: "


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
            adds = ", or ".join(f"epc task add {tracking.fix_item(ws, issue)} --title <title>" for _, issue in features)
            if len(features) == 1:
                branch, issue = features[0]
                return f"{task} of {branch} is {repo}#{issue.number}.1 of {issue.reference}, landed; for more work: " \
                    + adds
            held = ", ".join(f"{branch} as {repo}#{issue.number}.1 of {issue.reference}" for branch, issue in features)
            return f"{task} landed on the features {held}; for more work: {adds}"
        fix = tracking.patch_fix(ws, repo, patches[0], landed=True, held=False) if len(patches) == 1 else \
            tracking.patch_fix(ws, repo, landed=bool(patches) or None, held=False)
    return f"{task} is a patch's task, which has no line; {fix}"


def task_issue(ws, task):
    """(repo, issue number, session, the feature issue, its branch) of the task id task; refuses a
    patch's task."""
    repo = task_repo_named(ws, task)
    number = layout.task_issue(task)
    if number == 0:
        raise Failure(patch_refusal(ws, repo, task))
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
                          f"{tracking.patch_task(repo)}; {tracking.patch_fix(ws, repo, feature)}")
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


def unread_note(error, task, then):
    """The line naming the feature issue of task that went unread, error a tracking.Unread; then:
    what goes on unchecked."""
    rerun = ": rerun epc sync once the host answers" if error.host else ""
    return f"epc: {error.reference} went unread: {error.reason}; {then} unchecked{rerun}"


def titled_refusal(issue, task, titled, branch):
    if branch is not None and branch != titled:
        raise Failure(f"{issue.reference}, the issue of {task}, names the branch {titled} in its title; "
                      f"pass {titled} or no branch")


def blocked(task, status):
    if status.startswith(BLOCKED):
        raise Failure(f"{task} is {status}; once it clears: epc task unblock {task}")


def start_issue(ws, repo, task, branch):
    """(session, the feature issue, its branch) of task, a given branch checked against the issue's
    title; None where the issue goes unread and branch is given, warning. Refuses an issue unread
    without branch."""
    try:
        session, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None)
    except tracking.Unread as error:
        if branch is None:
            rerun = "rerun once the host answers, or " if error.host else ""
            raise Failure(f"{error.reference} went unread: {error.reason}; {rerun}name the feature branch: "
                          f"epc task start {task} <feature branch>") from None
        print(unread_note(error, task, f"{task} goes on {branch}"), flush=True)
        return None
    titled_refusal(issue, task, titled, branch)
    return session, issue, titled


def start(task, branch=None, cwd=None):
    """Adds the task worktree of task on its feature branch, its line In progress. The exit
    status."""
    ws = workspace_of(Path(cwd or Path.cwd()))
    repo = task_repo_named(ws, task)
    found = None
    if layout.task_issue(task) == 0:
        branch = branch or worktree.task_feature(ws, repo, task, f"epc task start {task} <branch>")
        tracking.check_patch(ws, repo, branch, task)
    else:
        found = start_issue(ws, repo, task, branch)
    if found is not None:
        session, issue, branch = found
        fix = tracking.fix_item(ws, issue)
        try:
            status = open_entry(issue.body, issue.reference, task, fix, "start")[3]
        except ValueError as error:
            raise Failure(str(error)) from None
        blocked(task, status)
    else:
        fix = shlex.join([branch] if len(ws.repos) == 1 else [branch, "--repo", repo])
    worktree.check_feature_folder(repo, branch, layout.path(ws, repo, branch), f"epc worktree add {fix}")
    failed = worktree.add_task(ws, repo, branch, task)
    if found is not None and (layout.path(ws, repo, branch, task) / ".git").exists():
        tracking.start(session, issue, branch, task)
    if failed:
        raise Failure("; ".join(failed))
    return 0


def finish(task, message, branch=None, cwd=None):
    """Lands task on its feature branch as one commit (worktree.land_task), the branch read as start
    reads it, else from the one task folder of a patch's task or of a task whose issue went unread,
    warning. Refuses a cancelled or blocked task and a task without its task folder. The exit
    status."""
    ws = workspace_of(Path(cwd or Path.cwd()))
    repo = task_repo_named(ws, task)
    usage = f"epc task finish {task} <branch> -m <message>"
    start_fix = f"start it: epc task start {task}"
    issue = None
    if layout.task_issue(task) != 0:
        try:
            _, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None)
        except tracking.Unread as error:
            branch = branch or worktree.task_feature(ws, repo, task, usage, start_fix)
            print(unread_note(error, task, f"{task} lands on {branch}"), flush=True)
        else:
            titled_refusal(issue, task, titled, branch)
            branch = titled
    else:
        branch = branch or worktree.task_feature(ws, repo, task, usage)
    if issue is not None:
        held = tracking.task_entries(body.lines_of(issue.body)[0]).get(task)
        if held is not None and held[2] == tracking.CANCELLED:
            raise Failure(f"{task} is {tracking.status_of(held[2], held[3])}; nothing to finish: for its work, "
                          f"epc task add {tracking.fix_item(ws, issue)} --title <title>")
        if held is not None:
            blocked(task, held[3])
    if not (layout.path(ws, repo, branch, task) / ".git").exists():
        if issue is None and layout.task_issue(task) == 0:
            start_fix = f"start it: {shlex.join(['epc', 'task', 'start', task, branch])}"
        raise Failure(f"no task folder holds {task} on {branch}; {start_fix}")
    return worktree.land_task(ws, task, message, branch)


def reason_of(reason):
    """reason, stripped; refuses an empty one and one of several lines."""
    held = (reason or "").strip()
    if not held or "\n" in held:
        raise Failure(f"--reason takes why the task ends, one line: {reason!r}")
    return held


def struck(text, reference, task, item, status):
    """text with the line of task struck through, its status status; a struck line stays. Refuses a
    checked task, naming the git revert of its commit."""
    index, title, rank, held = entry(text, reference, task, item)
    if rank == tracking.DONE:
        commit = "<commit>" if held == "checked" else held
        raise ValueError(f"{task} is checked, landed as {commit}; a landed task stays: undo it in a task of its own: "
                         f"git revert {commit}")
    if rank == tracking.CANCELLED:
        return text
    lines = Body(text)
    lines.lines[index] = tracking.render(task, title, tracking.CANCELLED, status)
    return lines.text()


def cancel(task, reason, branch=None, cwd=None, out=sys.stdout):
    """Removes the task worktree and branch of task, their work dropped and the branch's head
    printed, then strikes its line with reason, its section kept; a struck line stays, its task's
    worktree and branch removed alike. A patch's task cancels as cancel_patch does. The exit
    status."""
    reason = reason_of(reason)
    ws = workspace_of(Path(cwd or Path.cwd()))
    repo = task_repo_named(ws, task)
    if layout.task_issue(task) == 0:
        return cancel_patch(ws, repo, task, reason, branch, out)
    rerun = cancel_command(task, branch, reason)
    session, issue, titled = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None)
    titled_refusal(issue, task, titled, branch)
    item = tracking.fix_item(ws, issue)
    status = CANCELLED + reason
    try:
        _, _, rank, held = entry(issue.body, issue.reference, task, item)
        struck(issue.body, issue.reference, task, item, status)
    except ValueError as error:
        raise Failure(str(error)) from None
    failed = worktree.discard(ws, repo, titled, worktree.discarding(ws, repo, titled, rerun, task), rerun)
    if failed:
        raise Failure("; ".join(failed))
    if rank == tracking.CANCELLED:
        print(f"{issue.reference} task {task}: {held}, already", file=out)
        return 0
    wrote = write(session, issue, Edit(struck, issue.reference, task, item, status))
    print(f"{issue.reference} task {task}: {status}" + ("" if wrote else ", already"), file=out)
    return 0


def cancel_command(task, branch, reason):
    """The epc task cancel of task on branch, where given, with reason, as a fix names it."""
    return f"epc task cancel {task} " + shlex.join([*([branch] if branch else []), "--reason", reason])


def patch_pull(ws, repo, branch):
    """(the session, the patch's PR of branch closed unmerged) in ws's repo; (None, None) where its
    origin has no provider, (session, None) where it has no PR. Refuses PRs gone unread, a branch
    with a feature issue and an open or merged PR."""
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
        raise Failure(f"the PRs of {branch} went unread: {error}; rerun once the host answers") from None
    if issue is not None:
        raise Failure(f"{branch} has the feature issue {issue.reference}, which holds its tasks; cancel one of "
                      "them: epc task cancel <task> --reason <text>")
    if pull is not None and pull.state in ("open", "draft"):
        raise Failure(f"{pull.reference}, the PR of {branch}, is open; to re-plan the patch, give it a feature issue: "
                      f"epc plan add <epic> --pr {tracking.fix_item(ws, pull)}")
    if pull is not None and pull.state == "merged":
        raise Failure(f"{pull.reference}, the PR of {branch}, merged; a landed task stays: remove its worktree: "
                      f"epc worktree remove {shlex.quote(branch)}")
    return session, pull


def cancel_patch(ws, repo, task, reason, branch, out):
    """Cancels task, a patch's, on branch, else on its one task folder's branch: where the patch's PR
    closed unmerged, comments reason on it unless a comment of the PR holds it, then removes the
    patch's worktrees and branches, their work dropped; without a PR, its task worktree and branch
    alone. The exit status."""
    branch = branch or worktree.task_feature(ws, repo, task, f"epc task cancel {task} <branch> --reason <text>")
    rerun = cancel_command(task, branch, reason)
    session, pull = patch_pull(ws, repo, branch)
    dropping = worktree.discarding(ws, repo, branch, rerun, None if pull else task)
    if pull is not None:
        try:
            comments = session.pages(session.host.comments_url(pull.repo, pull.number))
        except provider.HostError as error:
            raise Failure(f"the comments of {pull.reference} went unread: {error}; rerun {rerun}") from None
        held = any((comment.get("body") or "").strip() == reason for comment in comments)
        try:
            if not held:
                session.comment(pull.repo, pull.number, reason)
        except provider.HostError as error:
            raise Failure(f"{pull.reference}: the reason went unwritten: {error}; rerun {rerun}") from None
        print(f"{pull.reference}: {'commented' if not held else 'holds the comment'} {reason}", file=out, flush=True)
    failed = worktree.discard(ws, repo, branch, dropping, rerun)
    if failed:
        raise Failure("; ".join(failed))
    print(f"epc: cancelled {task} of {branch}", file=out)
    return 0
