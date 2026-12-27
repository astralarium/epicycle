"""`epc feature ready`: asks the user to send a feature upstream, in a repo with an upstream."""

from __future__ import annotations

import contextlib
import re
import shlex
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TextIO

from . import body
from . import commit_message
from . import feature
from . import items
from . import layout
from . import provider
from . import review
from . import tracking
from . import worktree
from .git import Failure
from .git import default_base
from .git import git

# The section of the feature issue whose first fenced block is the message of the commit to send.
SECTION = "Upstream"
COMMIT = re.compile(r"/compare/[0-9a-f]{40}\.\.\.([0-9a-f]{40})\)")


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
) -> list[str]:
    """What keeps change, as feature.change gives it, from going upstream, each with its fix;
    the message aside.
    A change that issue asks the user to send is judged as a ready PR, any other as a draft."""
    if not change.sha:
        return [f"origin holds no branch {change.head}: finish a task of {issue.reference}"]
    session, sent = issues.session, change.sha == asked(issue)
    if sent:
        change = replace(change, state="open")
    rest = replace(issue, body=body.drop_need(issue.body, items.SEND))
    found = items.gates(session, change, rest, ws.root)
    found += [
        f"{pull.reference} is open for {change.head}, which goes upstream without a PR here: "
        f"run `gh pr close {pull.number} -R {pull.repo}`"
        for pull in items.other_pulls(session, change)
        if pull.head == change.head
    ]
    own_default = default_base(layout.path(ws, repo), repo)
    default = worktree.listed_base(ws, repo, *own_default)[0]
    if change.base != default:
        found.append(
            f"its base is {change.base}, not {default}: it can go upstream "
            f"once upstream merged {change.base}"
        )
    if sent:
        return found
    others = []
    for other in issues.features([issue.repo]):
        if other.number != issue.number:
            try:
                others.append(feature.change(ws, repo, other))
            except tracking.BASE_FAULTS:
                others.append(feature.change(ws, repo, other, own_default[0]))
    return found + [
        f"it holds commits of {other.reference}, {other.head}: it can go upstream "
        "once upstream holds them"
        for other in items.holders(session, change, ws.root, others, default)
    ]


def message_gates(
    ws: layout.Workspace,
    repo: str,
    issue: provider.Details,
    change: provider.Details,
    message: str,
) -> list[str]:
    """Why message, the first block of the section Upstream, is no message for change;
    any text passes for a head without epicycle.json."""
    fix = edit_fix(ws, issue)
    if not message.strip():
        return [f"{issue.reference} holds no message in a fenced block under `## {SECTION}`: {fix}"]
    primary = layout.path(ws, repo)
    if not review.head_uses_kit(primary, change):
        return []
    name = f"the message under {SECTION}"
    out = []
    if errors := commit_message.check(message):
        out.append(f"{name}: {', '.join(errors)}: {fix}")
    # A header that fails the strict form holds its `!` all the same.
    held = commit_message.LOOSE_HEADER.fullmatch(commit_message.message_lines(message)[0])
    found = review.breaking_commits(issue, ws, change, primary)
    if found and not (held and held["breaking"]):
        out.append(f"the title of {name} lacks `!`, {', '.join(found)} being breaking: {fix}")
    return out


def item(ws: layout.Workspace, repo: str, change: provider.Details, host: provider.GitHub) -> str:
    """The text of the item Send for change."""
    primary = layout.path(ws, repo)
    start = git("merge-base", worktree.host_base(primary, change.base), change.sha, cwd=primary)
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


def withdraw(session: provider.Session, issue: provider.Details, user: str, out: TextIO) -> None:
    """Takes the item Send from issue, last, so that a rerun redoes a failed step."""
    rest = body.drop_need(issue.body, items.SEND)
    if not body.pending(rest) and items.assigned(issue, user):
        session.unassign(issue.repo, issue.number, user)
        print(f"{issue.reference} unassigned {user}", file=out)
    items.resume(session, issue, out)
    edit = items.Edit(issue.reference, body.drop_need, items.SEND)
    session.edit_body(issue.repo, issue.number, edit)
    print(f"{issue.reference} no longer asks to send {issue.head}", file=out)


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
    ws = worktree.load(cwd)
    chosen = worktree.chosen_repos(ws, repos, cwd)
    if len(chosen) > 1:
        raise Failure(f"a feature is one repo's; name one of {', '.join(chosen)}")
    repo = chosen[0]
    if tracking.upstream_of(ws, repo) is None:
        raise Failure(
            f"{repo} lists no upstream, so its features have a PR: run `epc pr ready <pr>`"
        )
    named = ["--repo", repo] if len(ws.repos) > 1 else []
    again = shlex.join(["epc", "feature", "ready", branch, *named])
    host, own = tracking.served(ws, repo)
    if host is None:
        raise Failure(f"the origin of {repo} is on a host epc has no provider for")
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
        user = items.needed_user(session)
        primary, unread = layout.path(ws, repo), []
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
            found = gates(issues, ws, repo, issue, change)
            found += message_gates(ws, repo, issue, change, message)
        if found and body.drop_need(issue.body, items.SEND) != issue.body:
            withdraw(session, replace(issue, head=branch), user, out)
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
        items.hand(session, issue, out)
        # The status is best effort.
        session.advance(issue, "In review")
    except provider.HostError as error:
        raise Failure(f"{error}; run `{again}` again") from None
    return 0
