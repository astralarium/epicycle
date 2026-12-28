"""`epc feature ready` asks the user to send a feature upstream; `epc feature send` sends it."""

from __future__ import annotations

import contextlib
import re
import shlex
import sys
import tempfile
import webbrowser
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TextIO

from . import body
from . import commit_message
from . import config
from . import feature
from . import harness
from . import items
from . import layout
from . import privacy
from . import provider
from . import review
from . import style
from . import tasks
from . import tracking
from . import workspace
from . import worktree
from .git import Failure
from .git import default_base
from .git import git
from .git import is_ancestor
from .git import read_git
from .git import same_files

# The section of the feature issue whose first fenced block is the message of the commit to send.
SECTION = "Upstream"
COMMIT = re.compile(r"/compare/[0-9a-f]{40}\.\.\.([0-9a-f]{40})\)")
# The longest address of a filled form.
FORM_LIMIT = 8000


def asked(issue: provider.Details) -> str | None:
    """The commit that the open item Send of issue names; None without the item."""
    found = (COMMIT.search(held) for held in items.sends(issue.body))
    return next((match[1] for match in found if match), None)


def edit_fix(ws: layout.Workspace, issue: provider.Details) -> str:
    return f"run `epc issue edit {tracking.fix_item(ws, issue)} --old <file> --new <file>`"


def gates(
    issues: tracking.Issues,
    ws: layout.Workspace,
    repo: str,
    issue: provider.Details,
    change: provider.Details,
    pull: provider.Details | None = None,
) -> tuple[list[str], list[provider.Details]]:
    """(gates, together): what keeps change, as feature.change gives it, from going upstream,
    each with its fix, the message aside; together: as items.feature_waits gives it.
    pull: the upstream PR of change (tracking.read_sent).
    A change that issue asks the user to send is judged as a ready PR, any other as a draft."""
    if not change.sha:
        return [f"origin holds no branch {change.head}: finish a task of {issue.reference}"], []
    primary = layout.path(ws, repo)
    if pull and pull.state == "merged":
        return [worktree.ended_reason(change.head, pull)], []
    if pull and holds_files(primary, pull, change.sha):
        return [f"{pull.reference} has its files, so it takes no send before a new commit"], []
    session, sent = issues.session, change.sha == asked(issue)
    if sent:
        change = replace(change, state="open")
    rest = replace(issue, body=body.drop_need(issue.body, items.SEND))
    found, together = items.gates(session, change, rest, ws.root)
    found += [
        f"{pull.reference} is open for {change.head}, which goes upstream without a PR here: "
        f"run `gh pr close {pull.number} -R {pull.repo}`"
        for pull in items.other_pulls(session, change)
        if pull.head == change.head
    ]
    own_default = default_base(primary, repo)
    default = worktree.listed_base(ws, repo, *own_default)[0]
    if change.base != default:
        found.append(
            f"its base is {change.base}, not {default}: it can go upstream "
            f"once upstream merged {change.base}"
        )
    base = worktree.host_base(primary, default)
    found += filter(None, [unmerged(session.host, ws, change, base, primary, pull)])
    if sent:
        return found, together
    others = []
    for other in issues.features([issue.repo]):
        if other.number != issue.number:
            try:
                others.append(feature.change(ws, repo, other))
            except tracking.BASE_FAULTS:
                others.append(feature.change(ws, repo, other, own_default[0]))
    found += [
        f"it holds commits of {other.reference}, {other.head}: it can go upstream "
        "once upstream holds them"
        for other in items.holders(session, change, ws.root, others, default)
    ]
    return found, together


def holds_files(primary: Path, pull: provider.Details | None, head: str) -> bool:
    """Whether pull, the upstream PR of a feature, is open with the files of its commit head."""
    return pull is not None and pull.state in tracking.OPEN and same_files(primary, pull.sha, head)


def send_tip(primary: Path, branch: str) -> str | None:
    """Origin's commit of the send branch of branch; None without one."""
    ref = f"refs/remotes/origin/{tracking.sent_branch(branch)}"
    return read_git("rev-parse", "--verify", "--quiet", ref, cwd=primary)


def unmerged(
    host: provider.GitHub,
    ws: layout.Workspace,
    change: provider.Details,
    base: str,
    primary: Path,
    pull: provider.Details | None,
    ask: str = "run {}",
) -> str | None:
    """Why the send branch takes no send of change before change takes its commits, with the fix;
    None where it holds only sends of the feature. base: the ref of the default branch;
    pull: the upstream PR of change; ask: how the message tells its reader to run the merge."""
    sent, tip = tracking.sent_branch(change.head), send_tip(primary, change.head)
    if not tip:
        return None
    # A send branch of an earlier feature, merged: change would take its work back.
    past = is_ancestor(primary, tip, base) and not is_ancestor(primary, tip, change.sha)
    held = [tip] if past else worktree.unmerged_sends(primary, change.sha, tip, base)
    if not held:
        return None
    named = f"origin's {sent} has {', '.join(commit[:12] for commit in held)}"
    used = pull is not None and pull.state in tracking.OPEN
    if not used and worktree.last_sent(primary, change.sha, tip, base) is None:
        return (
            f"{named} and no commit of {change.head}: if no PR uses it, delete it on "
            f"{host.branch_page(change.repo, sent)}"
        )
    fix = ask.format(items.merge_command(change, ws.root, sent))
    return f"{named}, which {change.head} lacks: {fix}"


def message_gates(
    ws: layout.Workspace,
    repo: str,
    issue: provider.Details,
    change: provider.Details,
    message: str,
) -> list[str]:
    """Why message, the first block of the section Upstream, is no message for change;
    for a head without epicycle.json any text without a Task: trailer passes."""
    fix = edit_fix(ws, issue)
    if not message.strip():
        return [f"{issue.reference} holds no message in a fenced block under `## {SECTION}`: {fix}"]
    primary, name = layout.path(ws, repo), f"the message under {SECTION}"
    out, tip = [], send_tip(primary, change.head)
    if tip and not same_files(primary, tip, change.sha):
        base = worktree.host_base(primary, change.base)
        log = ("log", "--no-show-signature", "--format=%s", tip, "--not", base)
        title = message.strip().split("\n", 1)[0].strip()
        if title in git(*log, cwd=primary).splitlines():
            out.append(f"{name} has the title of an earlier send, `{title}`: {fix}")
    if any(map(tasks.TASK_TRAILER.match, message.splitlines())):
        out.append(f"{name} holds a `Task:` trailer, whose number is another issue upstream: {fix}")
    if not review.head_uses_kit(primary, change):
        return out
    if errors := commit_message.check(message):
        out.append(f"{name}: {', '.join(errors)}: {fix}")
    # A header that fails the strict form holds its `!` all the same.
    held = commit_message.LOOSE_HEADER.fullmatch(commit_message.message_lines(message)[0])
    found = review.breaking_commits(issue, ws, change, primary)
    if found and not (held and held["breaking"]):
        out.append(f"the title of {name} lacks `!`, {', '.join(found)} being breaking: {fix}")
    return out


def item(ws: layout.Workspace, repo: str, change: provider.Details, host: provider.GitHub) -> str:
    """The text of the item Send for change; its link starts at the last send, if there is one."""
    primary = layout.path(ws, repo)
    base, tip = worktree.host_base(primary, change.base), send_tip(primary, change.head)
    start = worktree.last_sent(primary, change.sha, tip, base) if tip else None
    if start in (None, change.sha):
        start = git("merge-base", base, change.sha, cwd=primary)
    page = host.compare_page(change.repo, start, change.sha)
    command = items.feature_command("send", change, ws.root)
    return (
        f"Read [the change]({page}) and its message under {SECTION}, "
        f"then run {command} in a terminal"
    )


def put(text: str, asks: str, again: str) -> str:
    """text with the open item Send reading asks, in place of one for an earlier commit.
    Raises ValueError, naming again as the rerun, where another item is unchecked."""
    rest = body.drop_need(text, items.SEND)
    items.settled(rest, again)
    with contextlib.suppress(ValueError):
        return body.put_need(text, items.SEND, asks)
    return body.put_need(rest, items.SEND, asks)


def withdraw(
    session: provider.Session, issue: provider.Details, user: str, sent: bool, out: TextIO
) -> None:
    """Takes the item Send from issue, last, so that a rerun redoes a failed step.
    sent: upstream reviews what the item asked for, so the issue keeps its status."""
    rest = body.drop_need(issue.body, items.SEND)
    if not body.pending(rest) and items.assigned(issue, user):
        session.unassign(issue.repo, issue.number, user)
        print(f"{issue.reference} unassigned {user}", file=out)
    if not sent:
        items.resume(session, issue, out)
    edit = items.Edit(issue.reference, body.drop_need, items.SEND)
    session.edit_body(issue.repo, issue.number, edit)
    print(f"{issue.reference} no longer asks to send {issue.head}", file=out)


def chosen(
    repos: Sequence[str], cwd: Path, fix: str
) -> tuple[layout.Workspace, str, provider.GitHub, str]:
    """(the workspace, its name of the feature's repo, the repo's host, its owner/repo).
    fix: what the refusal of a repo without an upstream says to do."""
    ws = worktree.load(cwd)
    named = worktree.chosen_repos(ws, repos, cwd)
    if len(named) > 1:
        raise Failure(f"a feature is one repo's; name one of {', '.join(named)}")
    repo = named[0]
    if tracking.upstream_of(ws, repo) is None:
        raise Failure(f"{repo} lists no upstream, so its features have a PR: {fix}")
    host, own = tracking.served(ws, repo)
    if host is None:
        raise Failure(f"the origin of {repo} is on a host epc has no provider for")
    return ws, repo, host, own


def ready(
    branch: str,
    repos: Sequence[str] = (),
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Puts the item Send for origin's commit of branch on its feature issue,
    assigns the user and turns the issue In review, once no gate is left.
    With a gate left, takes the item away where the issue holds it, and exits 0;
    else refuses and writes nothing."""
    cwd = Path(cwd or Path.cwd())
    ws, repo, host, own = chosen(repos, cwd, "run `epc pr ready <pr>`")
    named = ["--repo", repo] if len(ws.repos) > 1 else []
    again = shlex.join(["epc", "feature", "ready", branch, *named])
    try:
        session = provider.session_of(host, ws.root)
        issues = tracking.Issues(session, [own])
        issue = tracking.read_feature(issues, branch, own)
        if issue is None:
            raise Failure(
                f"{branch} has no open feature issue; "
                f"run `{tracking.issue_fix(issues, own, branch)}`"
            )
        tracking.check_owner(session, issue)
        user = session.user
        if user is None:
            raise Failure(session.no_user())
        primary, unread, sent, together = layout.path(ws, repo), [], False, []
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
            try:
                worktree.fetch_upstream(primary)
            except Failure as error:
                # The copy last fetched can still fail a gate, which takes the item away.
                unread = [worktree.one_line(error)]
            change = feature.change(ws, repo, issue)
        except tracking.BASE_FAULTS as error:
            change, found = issue, [f"{error}; name another as its base: {edit_fix(ws, issue)}"]
        except Failure as error:
            raise Failure(
                f"{issue.reference} stays as it is: {' '.join(str(error).split())}; "
                f"then run `{again}` again"
            ) from None
        else:
            message = next(iter(body.fenced(issue.body, SECTION)), "")
            title, _, rest = message.partition("\n")
            change = replace(change, title=title, body=rest)
            pull = None
            try:
                pull = tracking.read_sent(session, ws, repo, issue, needed=True)[1]
            except provider.HostError as error:
                if error.lasting:
                    tracking.note_unread(repo, branch, error)
                else:
                    unread.append(worktree.one_line(error))
            sent = holds_files(primary, pull, change.sha)
            found, together = gates(issues, ws, repo, issue, change, pull)
            found += message_gates(ws, repo, issue, change, message)
        if found and body.drop_need(issue.body, items.SEND) != issue.body:
            withdraw(session, replace(issue, head=branch), user, sent, out)
            for gate in found:
                print(f"{issue.reference}: {gate}", file=out)
            return 0
        if found or unread:
            raise Failure(
                f"{issue.reference} stays as it is: {'; '.join(found + unread)}; run `{again}` "
                "again once these clear"
            )
        edit = items.Edit(issue.reference, put, item(ws, repo, change, host), again)
        written = session.edit_body(own, issue.number, edit)
        print(
            f"{issue.reference} {'asks' if written else 'already asks'} {user} to send "
            f"{branch} at {change.sha[:12]}",
            file=out,
        )
        items.hand(session, issue, user, out)
        for other in together:
            print(
                f"{issue.reference} goes upstream on its own; {other.reference} waits for it",
                file=out,
            )
        # The status is best effort.
        session.advance(issue, "In review")
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again") from None
    return 0


def commit(primary: Path, files: str, parents: Sequence[str], message: str) -> str:
    """A commit with the files of the commit files, on no ref, its sign-off the last line:
    the user is author and committer, and git signs where commit.gpgSign is true."""
    # Without this setting git may make up an email address from the login and host name.
    known = ("-c", "user.useConfigOnly=true")
    name = git(*known, "var", "GIT_COMMITTER_IDENT", cwd=primary).rsplit(" ", 2)[0]
    signoff = f"Signed-off-by: {name}"
    signing = read_git("config", "--type=bool", "commit.gpgSign", cwd=primary) == "true"
    with tempfile.TemporaryDirectory(prefix="epicycle-send.") as folder:
        path = Path(folder) / "message"
        path.write_text(f"{message.strip()}\n", encoding="utf-8")
        signed = git(
            # No line of the message is a comment.
            *("-c", "core.commentChar=\x01"),
            "interpret-trailers",
            "--no-divider",
            "--where=end",
            "--if-exists=addIfDifferentNeighbor",
            f"--trailer={signoff}",
            str(path),
            cwd=primary,
        )
        if not signed.endswith(f"\n{signoff}"):
            # git puts a trailer ahead of a closing list of conflicts.
            signed = f"{message.strip()}\n\n{signoff}"
        path.write_text(f"{signed}\n", encoding="utf-8")
        return git(
            *known,
            "commit-tree",
            *(["-S"] if signing else []),
            *(arg for parent in parents for arg in ("-p", parent)),
            "-F",
            str(path),
            f"{files}^{{tree}}",
            cwd=primary,
        )


def shown(primary: Path, made: str) -> str:
    """The author and the message of the commit made, control characters escaped."""
    return escaped(
        git("log", "-1", "--no-show-signature", "--format=%an <%ae>%n%n%B", made, cwd=primary)
    )


def escaped(text: str) -> str:
    return "\n".join(map(style.escaped, text.split("\n")))


def form(
    host: provider.GitHub, upstream: str, base: str, own: str, branch: str, template: str
) -> str:
    """The address of upstream's new-PR form for the send branch of branch,
    template as its description where the address stays short enough."""
    head = tracking.sent_branch(branch)
    page = host.new_pull_page(upstream, base, own, head, template)
    return page if len(page) <= FORM_LIMIT else host.new_pull_page(upstream, base, own, head)


def sendable(issue: provider.Details, branch: str, head: str | None, ask: str) -> str:
    """The commit that the item Send of issue names; refuses unless it is head, origin's branch.
    ask: what the user asks the agents to run."""
    held = asked(issue)
    if held is None:
        raise Failure(f"{issue.reference} has no open item `Send`: ask the agents to run `{ask}`")
    if held != head:
        at = f"is at {head[:12]}" if head else "is gone"
        raise Failure(
            f"origin's {branch} {at}, and the item `Send` of {issue.reference} names "
            f"{held[:12]}: ask the agents to run `{ask}`"
        )
    return held


def send(
    branch: str,
    repos: Sequence[str] = (),
    cwd: str | Path | None = None,
    out: TextIO = sys.stdout,
) -> int:
    """Pushes the commit that the item Send names to the send branch as one commit of the user,
    with the record of it (workspace.SENT),
    unless that branch has its files or the user declines (1), then opens upstream's new-PR form.
    A later send goes on the send branch's head,
    which is refused while it has a commit the feature lacks;
    where upstream's default branch holds that head, as a first one.
    Refuses once the feature's upstream PR merged, and prints the page of an open one instead.
    Reads the host as the user and writes nothing there but the push."""
    from . import doctor

    named = [word for name in repos for word in ("--repo", name)]
    command = shlex.join(["epc", "feature", "send", branch, *named])
    harness.user_only(command)
    if not sys.stdin.isatty():
        raise Failure(f"a send asks before it pushes: run `{command}` in a terminal")
    cwd = Path(cwd or Path.cwd())
    ws, repo, host, own = chosen(repos, cwd, f"read and merge the PR of {branch}")
    primary, upstream = layout.path(ws, repo), tracking.upstream_of(ws, repo)
    assert upstream is not None
    named = ["--repo", repo] if len(ws.repos) > 1 else []
    again = shlex.join(["epc", "feature", "send", branch, *named])
    sent = tracking.sent_branch(branch)
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
        default, base = worktree.listed_base(ws, repo, *default_base(primary, repo), fetch=True)
        session = provider.user_session(host)
        issue = tracking.read_feature(tracking.Issues(session, [own]), branch, own)
        if issue is None:
            raise Failure(f"{own} has no open feature issue for {branch}")
        head = read_git(
            "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}", cwd=primary
        )
        files = sendable(
            issue, branch, head, shlex.join(["epc", "feature", "ready", branch, *named])
        )
        message, template, *_ = [*body.fenced(issue.body, SECTION), "", ""]
        pull = tracking.read_sent(session, ws, repo, issue, needed=True)[1]
        if pull and pull.state == "merged":
            raise Failure(worktree.ended_reason(branch, pull))
        tip = send_tip(primary, branch)
        if tip and same_files(primary, tip, files):
            made = tip
        elif message.strip():
            start = git("merge-base", base, files, cwd=primary)
            parents = [start]
            if tip:
                feature = replace(issue, head=branch, sha=files)
                ask = "ask the agents to run {}"
                if held := unmerged(host, ws, feature, base, primary, pull, ask):
                    raise Failure(held)
                # Upstream's newest commit in the feature, where the feature took one since.
                if not is_ancestor(primary, tip, start):
                    parents = [tip, *([] if is_ancestor(primary, start, tip) else [start])]
            made = commit(primary, files, parents, message)
        else:
            raise Failure(
                f"{issue.reference} has no message in a fenced block under `## {SECTION}`: "
                "write it there"
            )
        held = privacy.refusals(
            primary,
            [made],
            f"ask the agents to take that out, then run `{again}` again",
            workspace=ws.root,
            named=[(f"the second block under {SECTION} of {issue.reference}", template)],
        )
        if held:
            raise Failure("\n".join(held))
        pushed = made == tip
        if not pushed:
            # Of a merge, what it holds beyond git's own merge of its parents.
            stat = ("show", "--remerge-diff", "--stat", "--no-color", "--no-show-signature")
            files_changed = escaped(git(*stat, "--format=", made, cwd=primary))
            print(f"{shown(primary, made)}\n\n {files_changed}\n", file=out, flush=True)
            if not doctor.agreed("Send this? [y/N] "):
                print("sent nothing", file=out)
                return 1
            refs = (f"{made}:refs/heads/{sent}", f"{files}:{workspace.SENT}{made}")
            git("push", "-q", "--atomic", "origin", *refs, cwd=primary)
            print(f"pushed {made[:12]} to {sent} of {own}", file=out)
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again") from None
    except Failure as error:
        raise Failure(worktree.one_line(error)) from None
    if pull and pull.state != "closed":
        print(f"the PR of {branch}: {host.pull_page(pull.repo, pull.number)}", file=out)
        return 0
    if pushed:
        print(
            f"{sent} of {own} has these files in the commit of\n\n{shown(primary, made)}\n\n"
            "edit the title and the description in the form",
            file=out,
        )
    page = form(
        host, upstream, default.removeprefix(f"{config.UPSTREAM}/"), own, branch, template.strip()
    )
    print(f"create the PR of {branch}: {page}", file=out)
    if template.strip() and "&body=" not in page:
        print(
            f"the second block under {SECTION} of {issue.reference} is too long for the form: "
            "copy it into the description",
            file=out,
        )
    webbrowser.open(page)
    return 0
