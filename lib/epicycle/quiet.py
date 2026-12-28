"""The quiet features: no write of the orchestrator for a day, and nothing to wait for."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING
from typing import NamedTuple

from . import body
from . import epic
from . import fields
from . import items
from . import membership
from . import orchestrator
from . import provider
from . import tasks
from . import tracking
from .watch import shifted

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import Mapping
    from collections.abc import Sequence

    from . import layout

    # Gives the item of a (owner/repo, number) key; None where the host holds none.
    Find = Callable[[tuple[str, int]], provider.Details | None]

DAY = 24 * 60 * 60


class Feature(NamedTuple):
    issue: provider.Details
    pulls: Sequence[provider.Details]  # its open PRs
    # Gives (whether the host answered, its upstream PR); None in a repo without an upstream.
    sent: Callable[[], tuple[bool, provider.Details | None]] | None = None


class Quiet(NamedTuple):
    issue: provider.Details
    owner: str
    since: str  # the last change of its issue and PRs, ISO 8601 UTC


def judge(
    features: Sequence[Feature],
    own: str | None,
    now: str,
    known: Mapping[tuple[str, int], provider.Details],
    read: Find,
) -> tuple[list[Quiet], str | None]:
    """(the quiet features at now, the next time one falls quiet if nothing changes, else None).
    features: the open features of the workspace's repos.
    own: the name of the orchestrator that judges, whose features are never quiet.
    known: the items read already, by key.
    read: finds any other item; called only for a feature otherwise quiet."""
    last = {}
    for feature in features:
        owner = owner_of(feature)
        last[owner.lower()] = max(last.get(owner.lower(), ""), changed(feature))
    quiet, later = [], []
    for feature in features:
        owner = owner_of(feature)
        if (
            not orchestrator.names(owner)
            or orchestrator.same(owner, own)
            or any(pull.state != "draft" for pull in feature.pulls)
            or body.pending(feature.issue.body)
        ):
            continue
        # The known items come first: they can spare each read.
        for find in (known.get, lambda key: known.get(key) or read(key)):
            free = free_since(feature, find)
            if free is None:
                break
            falls = shifted(max(last[owner.lower()], free), DAY)
            if falls > now:
                later.append(falls)
                break
        else:
            quiet.append(Quiet(feature.issue, owner, changed(feature)))
    return quiet, min(later, default=None)


def quiet_features(
    session: provider.Session,
    issues: Iterable[provider.Details],
    pulls: Callable[[str], Iterable[provider.Details]],
    known: Iterable[provider.Details],
) -> tuple[list[Quiet], str | None]:
    """judge of the open feature issues at the host's time.
    Without an agents' identity no feature has an owner, and none is quiet.
    pulls: the open PRs of an owner/repo; known: other items read already."""

    def sent(issue: provider.Details) -> Callable[[], tuple[bool, provider.Details | None]] | None:
        held = tracking.repo_of(session, issue.repo)
        if held is None or tracking.upstream_of(*held) is None:
            return None
        return lambda: tracking.read_sent(session, *held, issue)

    if not session.identified() or session.now is None:
        return [], None
    features = [
        Feature(issue, epic.claims(session, issue, pulls(issue.repo)), sent(issue))
        for issue in issues
    ]
    read = (*known, *(item for feature in features for item in (feature.issue, *feature.pulls)))
    return judge(
        features,
        tracking.own_name(session),
        session.now,
        {item.key: item for item in read},
        functools.lru_cache(maxsize=None)(lambda ref: session.item(*ref)),
    )


def owner_of(feature: Feature) -> str:
    return tracking.owner_of(feature.issue.body) or ""


def changed(feature: Feature) -> str:
    return max(item.updated for item in (feature.issue, *feature.pulls))


def free_since(feature: Feature, find: Find) -> str | None:
    """When the last wait of the feature's work ended, empty for work that never waited;
    None while all of it waits, where only a PR is missing
    and while its upstream PR is open or unknown."""
    issue, pulls, sent = feature
    lines = body.lines_of(issue.body)[0]
    # Only a task's name counts here, so any name serves as its repo's folder.
    held = tracking.task_lines(lines, "repo")
    unfinished = {
        task.name: (task, line)
        for task, (_, line) in held.items()
        if line.rank in (fields.PLANNED, fields.STARTED)
    }
    if not unfinished:
        if sent is None:
            waiting = not pulls
        else:
            read, upstream = sent()
            if not read:
                return None
            waiting = upstream is not None and upstream.state in ("open", "draft")
        awaited = [((issue.repo, number), "") for number in items.awaited(issue.body)]
        return None if waiting else ended(awaited, find)
    found = []
    for task, line in unfinished.values():
        waits = waits_of(issue, lines, task, line)
        own = {name for ref, name in waits if membership.key(ref) == issue.key}
        # A task behind another of its feature goes on after that one, which is judged itself.
        if own & (unfinished.keys() - {task.name}):
            continue
        since = ended([wait for wait in waits if membership.key(wait[0]) != issue.key], find)
        if since is not None:
            found.append(since)
    return min(found, default=None)


def blocker(issue: provider.Details, line: fields.TaskLine) -> tuple[str, int] | None:
    """(owner/repo, number) of the item that blocks the task of line, a line of issue."""
    if not line.blocked:
        return None
    # A note may follow the item.
    named, _, _ = line.status.removeprefix(fields.BLOCKED).partition(" ")
    return membership.reference(named.rstrip(",:;."), issue.repo)


def waits_of(
    issue: provider.Details, lines: list[str], task: layout.Task, line: fields.TaskLine
) -> list[tuple[tuple[str, int], str]]:
    """((owner/repo, number), task name) of each item task names in its Waits for,
    and of the item that blocks it, with an empty task name.
    lines: those of issue."""
    ref = blocker(issue, line)
    out = [(ref, "")] if ref else []
    return out + tasks.wait_items(lines, task, issue.repo)


def ended(waits: list[tuple[tuple[str, int], str]], find: Find) -> str | None:
    """When the last of waits, as waits_of gives them, ended: the last change of its closed item;
    empty for none, None while one is open or stays unreadable.
    A wait that names nothing the host holds is none."""
    found = []
    for ref, name in waits:
        try:
            item = find(membership.key(ref))
        except provider.HostError as error:
            if not error.lasting:
                raise
            return None
        if item is None or name and name not in tracking.named_lines(body.lines_of(item.body)[0]):
            continue
        if item.state in ("open", "draft"):
            return None
        found.append(item.updated)
    return max(found, default="")
