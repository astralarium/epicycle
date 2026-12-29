"""`epc status`: what waits for a person, what is ready next and how far the work is."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TextIO

from . import autopilot
from . import body
from . import config
from . import epic
from . import fields
from . import items
from . import launcher
from . import layout
from . import provider
from . import review
from . import steps
from . import style
from . import tracking
from .git import Failure

COMMAND = "epc status"
# The verdict of session.checks -> the words of a ready PR's state.
MERGEABLE = {"passed": "checks green", "pending": "checks running"}
UNMERGEABLE = {"failed": "checks failed", "conflicting": "conflicts with its base"}
CHECKS = {**MERGEABLE, **UNMERGEABLE}
# The headings whose rows wait for the user.
WAITING = ("Needs attention", "Ready to merge")
WIDTH = 44


def cut(title: str) -> str:
    """title without a feature's branch and escape codes, which take no width, cut to WIDTH."""
    title = style.ESCAPES.sub("", title)
    if match := epic.FEATURE_TITLE.match(title):
        title = title[match.end() :].strip()
    return title if len(title) <= WIDTH else f"{title[: WIDTH - 3]}..."


def tasks_of(text: str) -> list[fields.TaskLine]:
    """The task lines of an issue's text, cancelled tasks left out."""
    lines = tracking.named_lines(body.lines_of(text)[0]).values()
    return [line for _, line in lines if line.rank != fields.CANCELLED]


def progress(text: str, upstream: bool = False) -> str | None:
    """How far a feature is, by its issue's task lines; None where nobody has started it.
    upstream: whether its repo's features go to an upstream, where no final review shows."""
    tasks = tasks_of(text)
    if all(line.rank == fields.PLANNED for line in tasks):
        return None
    left = [line for line in tasks if line.rank != fields.DONE]
    if not left:
        return "all tasks finished" if upstream else "all tasks finished, in final review"
    said = f"{items.plural(len(left), 'task')} open"
    if any(line.status.startswith("Review ") for line in left):
        return f"{said}, in fixes after review"
    if any(line.rank == fields.STARTED and not line.blocked for line in left):
        return f"{said}, in progress"
    blocker = next(filter(None, (line.blocker for line in left)), "")
    return f"{said}, waits for {blocker}" if blocker else said


def checks_words(session: provider.Session, pull: provider.Details, root: Path) -> str:
    """The state of a PR's head checks, or that it conflicts with its base; root: the workspace.
    Empty for a draft whose checks the host refuses."""
    read = review.head_checks if pull.state == steps.READY else review.draft_checks
    checks = read(session, pull, root)
    if checks is None:
        return ""
    # session.checks reads the conflict only for a head without checks.
    if checks.verdict == "conflicting" or session.pull(pull.repo, pull.number).conflicts:
        return CHECKS["conflicting"]
    if checks.verdict == "passed" and not checks.runs:
        return "no checks"
    return CHECKS[checks.verdict]


def open_items(session: provider.Session, issue: provider.Details) -> int:
    """How many unchecked items of issue wait for the workspace's user."""
    if session.user is not None and issue.assignees and not items.assigned(issue, session.user):
        return 0
    return len(items.unchecked(issue.body))


def overview(reading: steps.Reading) -> list[str]:
    """The lines epc status prints. A host left unread raises Unread."""
    try:
        return lines_of(reading)
    except provider.HostError as error:
        raise steps.Unread(f"cannot read GitHub: {error}; run `{COMMAND}` again", error) from None


def lines_of(reading: steps.Reading) -> list[str]:
    ws = reading.ws
    repos, hidden = {}, []
    for name in ws.repos:
        host, own = tracking.served(ws, name)
        if host is None:
            hidden.append(f"{name} is not on GitHub, so it is not shown.")
        else:
            repos.setdefault(own.lower(), (name, own, host))
    # Each row is (number, title, state).
    asked, ready, later, started = [], [], [], []
    for name, own, host in repos.values():
        session = reading.session(host)
        prefix = name if len(ws.repos) > 1 else ""
        try:
            pulls = reading.pulls(session, own)
        except steps.Unread as error:
            if error.error is None or error.error.status not in epic.GONE:
                raise
            hidden.append(f"GitHub does not find {name}, so it is not shown.")
            continue
        opened = sorted(reading.opened(session, own), key=lambda issue: issue.number)
        upstream = tracking.upstream_of(ws, name) is not None
        stood = set()
        for pull in sorted(pulls, key=lambda pull: pull.number):
            if pull.state != steps.READY:
                continue
            claimed = [issue for issue in opened if epic.claims(session, issue, [pull])]
            item = claimed[0] if len(claimed) == 1 else pull
            # An issue with an open item has its own line, in place of its PR's.
            if item is not pull and open_items(session, item):
                continue
            stood.add(item.key)
            said = checks_words(session, pull, ws.root)
            # The user cannot merge such a PR: the agents still work on it.
            part = started if said in UNMERGEABLE.values() else ready
            part.append((f"{prefix}#{pull.number}", cut(item.title), said))
        for issue in opened:
            if issue.key in stood or not session.trusted(own, issue.author):
                continue
            number, title = f"{prefix}#{issue.number}", cut(issue.title)
            if held := open_items(session, issue):
                asked.append((number, title, items.plural(held, "open item")))
                continue
            if tracking.title_branch(issue.title) is None:
                continue
            finished = all(line.rank == fields.DONE for line in tasks_of(issue.body))
            claimed = epic.claims(session, issue, pulls) if finished else []
            drafts = [pull for pull in claimed if pull.state != steps.READY]
            numbers = {pull.number for pull in pulls}
            after = [number for number in items.awaited(issue.body) if number in numbers]
            said = checks_words(session, drafts[0], ws.root) if drafts else ""
            if said in UNMERGEABLE.values():
                started.append((number, title, f"done, {said}"))
            elif finished and after:
                named = ", ".join(f"{prefix}#{pr}" for pr in after)
                later.append((number, title, f"done, after {named}"))
            elif drafts and items.waits(issue.body):
                later.append((number, title, "done, to be marked ready"))
            elif said := progress(issue.body, upstream):
                started.append((number, title, said))
    lines = laid_out(
        [
            ("Needs attention", asked),
            ("Ready to merge", ready),
            ("Ready next", later),
            ("In progress", started),
        ],
        epic_rows(reading),
        "running" if autopilot.running(ws.root) else "not running here",
    )
    return lines + hidden


def epic_rows(reading: steps.Reading) -> list[tuple[str, str]]:
    rows = []
    for held in reading.epics():
        subs = [sub for sub in held.subs if tracking.title_branch(sub.title) and not sub.dropped]
        merged = sum(sub.state != "open" for sub in subs)
        title = cut(held.issue.title)
        if not title.startswith("Epic"):
            title = f"Epic: {title}"
        rows.append((title, f"{merged} of {items.plural(len(subs), 'feature')} merged"))
    return rows


def laid_out(
    parts: list[tuple[str, list[tuple[str, str, str]]]],
    epics: list[tuple[str, str]],
    autopilot_state: str,
) -> list[str]:
    """Each part's heading and rows, then the epics and the autopilot,
    numbers, titles and states in columns over the whole."""
    numbers = max((len(row[0]) for _, rows in parts for row in rows), default=0)
    headed = [
        (heading, [(f"  {number:<{numbers}}  {title}", state) for number, title, state in rows])
        for heading, rows in parts
    ]
    heads = [head for _, rows in headed for head, _ in rows] + [head for head, _ in epics]
    width = max(map(len, heads), default=0) + 2
    waiting = any(rows for heading, rows in parts if heading in WAITING)
    out = [] if waiting else ["Nothing needs attention.", ""]
    for heading, rows in headed:
        if rows:
            out += [heading, *(f"{head:<{width}}{state}" for head, state in rows), ""]
    out += [f"{head:<{width}}{state}" for head, state in epics]
    return [*out, f"Autopilot: {autopilot_state}"]


def main(cwd: str | Path | None = None, out: TextIO = sys.stdout) -> int:
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    for line in overview(steps.Reading(config.load_workspace(root), COMMAND)):
        style.emit(line, None, out)
    return 0
