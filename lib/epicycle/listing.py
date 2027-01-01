"""`epc worktree list`: a workspace's checkouts at a glance."""

from __future__ import annotations

import contextlib
import os
import shlex
from collections.abc import Iterable
from pathlib import Path

from . import agent
from . import epic
from . import history
from . import items
from . import layout
from . import orchestrator
from . import provider
from . import tracking
from . import work
from . import worktree
from .git import Failure
from .git import branch_config
from .git import git
from .git import is_ancestor
from .git import task_branch
from .layout import folder_task

TROUBLE = "checkouts in trouble"
OTHERS = "other orchestrators"


def base_ref(primary: Path, repo: str, branch: str) -> tuple[str, str]:
    """Returns (name, ref) of the feature's base: its epicycleBase,
    else, where that is unset or names no branch, the branch the feature merges into."""
    base = branch_config(primary, branch, worktree.BASE_KEY)
    if base is not None:
        with contextlib.suppress(Failure):
            return worktree.base_of(primary, repo, base)
    name, ref, _ = worktree.target_branch(primary, repo)
    return name, ref


def last_task(primary: Path, repo: str, base: str, branch: str) -> tuple[str, str] | None:
    """Returns (task, summary) of the newest task commit, or None.
    Skips the commits of a merged branch."""
    log = tracking.task_log(primary, repo, "--first-parent", f"{base}..refs/heads/{branch}")
    return next(((tasks[0], summary) for _, _, tasks, summary in log if tasks), None)


def ahead(primary: Path, base: str, rev: str | None) -> int:
    return int(git("rev-list", "--count", f"{base}..{rev}", cwd=primary))


def feature_fields(ws: layout.Workspace, repo: str, branch: str) -> list[str]:
    primary = layout.path(ws, repo)
    try:
        name, ref = history.listed_base(ws, repo, *base_ref(primary, repo, branch))
        found = last_task(primary, repo, ref, branch)
        newest = f"task {found[0]}: {found[1]}" if found else "no task finished"
        return [newest, f"{ahead(primary, ref, f'refs/heads/{branch}')} ahead of {name}"]
    except Failure as error:
        return [str(error)]


def task_fields(primary: Path, entry: worktree.Listed, feature: str | None) -> list[str]:
    held = entry.branch or "detached"
    if feature is None:
        return [held]
    try:
        count = ahead(primary, f"refs/heads/{feature}", entry.head)
    except Failure as error:
        return [str(error)]
    return [held, f"{count} ahead of {feature}"]


def task_order(folder: str) -> tuple[bool, str, int, int]:
    """Sorts task folders by repo, then by number.
    A folder outside the task form sorts last, by name."""
    task = folder_task(folder)
    if task is None:
        return True, folder, 0, 0
    return False, task.repo, task.number, task.k


class Row:
    """One checkout: path relative to the workspace root; fields print comma-separated;
    lookup, (primary, repo, branch) for a feature worktree, adds its PR to the fields."""

    def __init__(
        self, path: str, fields: list[str], lookup: tuple[Path, str, str] | None = None
    ) -> None:
        self.path, self.fields, self.lookup = path, fields, lookup


def entry_of(listed: Iterable[worktree.Listed], root: Path) -> worktree.Listed | None:
    return next((item for item in listed if item.path == os.path.realpath(root)), None)


def of_task(branch: str, place: layout.Place) -> bool:
    kind, _, rest = branch.partition("/")
    feature, _, task = rest.rpartition("/")
    return kind == "task" and task == place.task and feature == place.folder


def repo_of(place: layout.Place) -> str:
    """The repo of a place of a checkout."""
    assert place.repo is not None
    return place.repo


def folder_rows(
    ws: layout.Workspace,
    branch: str | None,
    places: list[layout.Place],
    listed: dict[str, list[worktree.Listed]],
) -> tuple[list[Row], list[Row]]:
    """Returns (rows, task rows holding another branch than the task branch).
    branch None: task folders only, a repo of one holding no local branch of the folder's name."""
    rel = ws.root.resolve()
    order = list(ws.repos)
    rows, apart = [], []
    own = sorted(
        (p for p in places if p.task is None),
        key=lambda p: (p.kind == "peer", order.index(repo_of(p))),
    )
    for place in own:
        assert place.root is not None and place.repo is not None
        path = os.path.relpath(place.root, rel)
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
            continue
        primary = layout.path(ws, place.repo)
        entry = entry_of(listed.get(place.repo, ()), place.root)
        detached = ["detached"] if entry is not None and entry.branch is None else []
        assert branch
        if detached and not worktree.has_branch(primary, branch):
            rows.append(Row(path, detached))
            continue
        rows.append(
            Row(
                path,
                detached + feature_fields(ws, place.repo, branch),
                (primary, place.repo, branch),
            )
        )
    tasks = sorted(
        (p for p in places if p.task is not None),
        key=lambda p: (task_order(p.task or ""), order.index(repo_of(p))),
    )
    for place in tasks:
        assert place.root is not None and place.repo is not None and place.task is not None
        path = os.path.relpath(place.root, rel)
        entry = entry_of(listed.get(place.repo, ()), place.root)
        named = task_branch(branch, place.task) if branch is not None else None
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
        elif entry is None:
            continue
        elif branch is not None and entry.branch not in (None, named):
            apart.append(Row(path, [f"has {entry.branch} checked out in place of {named}"]))
        elif branch is None and entry.branch is not None and not of_task(entry.branch, place):
            rows.append(
                Row(path, [f"has {entry.branch} checked out, a branch of another task folder"])
            )
        else:
            rows.append(Row(path, task_fields(layout.path(ws, place.repo), entry, branch)))
    return rows, apart


def pull_requests(rows: list[Row]) -> None:
    """Appends each feature row's open PR to its fields."""
    from . import provider

    asked = [(row, row.lookup) for row in rows if row.lookup]
    heads = []
    for _, (primary, repo, branch) in asked:
        base = None
        with contextlib.suppress(Failure):
            base = base_ref(primary, repo, branch)[0]
        heads.append((primary, branch, base))
    for (row, _), pull in zip(asked, provider.open_pulls(heads)):
        if pull is not None:
            row.fields.append(pull_field(pull, f"#{pull.number}"))


def upstream_pulls(ws: layout.Workspace, rows: list[Row]) -> None:
    """Appends the open upstream PR of each feature row to its fields;
    one that goes unread stays out."""
    for repo in ws.repos:
        host, own = tracking.served(ws, repo)
        asked = [(row, row.lookup[2]) for row in rows if row.lookup and row.lookup[1] == repo]
        if not asked or host is None or tracking.upstream_of(ws, repo) is None:
            continue
        with contextlib.suppress(provider.HostError):
            session = provider.session_of(host, ws.root)
            issues = tracking.Issues(session, [own])
            for row, branch in asked:
                with contextlib.suppress(tracking.Doubled):
                    issue = issues.feature(branch, own)
                    pull = tracking.read_sent(session, ws, repo, issue)[1] if issue else None
                    if pull is not None and pull.state in tracking.OPEN:
                        row.fields.append(pull_field(pull, pull.reference))


def pull_field(pull: provider.Details, name: str) -> str:
    ready = "draft" if pull.state == "draft" else "ready"
    return f"PR {name} {ready} into {pull.base}"


def orchestrator_line(ws: layout.Workspace) -> str | None:
    """None where agents have no identity and nothing is owned."""
    if not agent.has_identity(ws.root):
        return None
    try:
        held = orchestrator.read_id(ws.root)
    except items.Failure as error:
        return f"orchestrator: {error}"
    if held is None:
        return "orchestrator: none"
    try:
        session = provider.session_of(provider.PROVIDERS[0], ws.root)
        return f"orchestrator: {tracking.own_name(session)}"
    except provider.HostError as error:
        return f"orchestrator: {held}; cannot read its login: {error}"


def other_rows(ws: layout.Workspace) -> list[Row]:
    """The open features of the workspace's repos whose Owner line names another orchestrator,
    each with its owner and the date of its last change; a repo that goes unread says so."""
    if not agent.has_identity(ws.root):
        return []
    host, rows = provider.PROVIDERS[0], []
    try:
        session = provider.session_of(host, ws.root)
    except provider.HostError as error:
        return [Row("open issues", [f"cannot read: {error}"])]
    for repo in epic.workspace_repos(ws.root, host):
        try:
            for issue in session.open_issues(repo):
                if tracking.title_branch(issue.title) is None:
                    continue
                held = tracking.other_owner(session, issue.body)
                if held is not None and session.trusted(repo, issue.author):
                    owner = held if orchestrator.names(held) else f"no orchestrator ({held})"
                    rows.append(Row(issue.reference, [owner, f"last change {issue.updated}"]))
        except (provider.HostError, items.Failure) as error:
            rows.append(Row(repo, [f"cannot read its open issues: {error}"]))
    return rows


def folder_feature(ws: layout.Workspace, folder: str, places: list[layout.Place]) -> str | None:
    """Why folder, judged by its task worktrees, is no feature's; None where it is one's."""
    held = all(
        worktree.has_branch(layout.path(ws, repo_of(place)), folder)
        for place in places
        if place.task is not None and place.kind == "task"
    )
    return None if held else work.no_branch(folder)


def lost_peer(ws: layout.Workspace, place: layout.Place, entry: worktree.Listed) -> bool:
    """Whether the unlocked worktree at place is a peer: by its saved mark,
    else as a detached worktree in a task folder of a repo without the task branch."""
    if entry.peer:
        return True
    if entry.branch is not None or place.task is None:
        return False
    assert place.folder is not None
    task = folder_task(place.task)
    if task is None and place.task != worktree.MERGE_TASK:
        return False
    if task is not None and task.repo == place.repo:
        return False
    primary = layout.path(ws, repo_of(place))
    return not worktree.has_branch(primary, task_branch(place.folder, place.task))


def finish_step(ws: layout.Workspace, place: layout.Place, peer: bool) -> str:
    """The step that finishes the unfinished worktree at place, or drops a merge's.
    epc sync leaves out the peers of a feature started with --peers:
    the command of the folder's own worktree finishes those."""
    folder, repo = place.folder, repo_of(place)
    assert folder is not None
    if peer:
        held = [
            primary.name for primary, _ in worktree.held_configs(ws, folder, worktree.PEERS_KEY)
        ]
        if not held:
            return "run `epc sync`"
        # A start in a repo whose worktree is finished leaves the peers as they are.
        admins = {name: layout.gitdir_of(layout.path(ws, name, folder)) for name in held}
        repo = next(
            (name for name, admin in admins.items() if admin and layout.mark_of(admin).unfinished),
            held[0],
        )
    if place.task == worktree.MERGE_TASK:
        return f"run `{worktree.abort_fix(folder)}`, which deletes the files there"
    if place.task is not None:
        return f"run `epc task start {folder_task(place.task)} {shlex.quote(folder)}`"
    return f"run `epc feature start {shlex.quote(folder)} --repo {repo}`"


def trouble_of(ws: layout.Workspace, place: layout.Place, entry: worktree.Listed) -> str | None:
    """What is wrong with the linked worktree at place, with the command that ends it:
    a peer without its lock, or a worktree that a run, now ended, left unfinished."""
    assert place.root is not None and place.folder is not None
    primary = layout.path(ws, repo_of(place))
    target = shlex.quote(str(place.root))
    if not entry.locked:
        if not lost_peer(ws, place, entry):
            return None
        lock = f'git -C {shlex.quote(str(primary))} worktree lock --reason "{layout.PEER_LOCK}"'
        return f"a peer without its lock; run `{lock} {target}`"
    admin = layout.gitdir_of(place.root)
    if admin is None or worktree.adding(place.root) is not None:
        return None
    mark = layout.mark_of(admin)
    if not mark.unfinished:
        return None
    branch = task_branch(place.folder, place.task) if place.task else place.folder
    if not mark.peer and entry.branch != branch:
        return None
    # A run killed in git merge leaves its mark on a merge that a person can finish.
    if place.task == worktree.MERGE_TASK and not mark.peer:
        merged = not is_ancestor(primary, f"refs/heads/{branch}", f"refs/heads/{place.folder}")
        if merged or (admin / "MERGE_HEAD").exists():
            return None
    removal = worktree.unwritten_fix(primary, place.root)
    if removal:
        return f"git did not finish writing its files; {removal}"
    return f"epc did not finish adding it; {finish_step(ws, place, mark.peer)}"


def moved_rows(ws: layout.Workspace, listed: dict[str, list[worktree.Listed]]) -> list[Row]:
    """A row for each feature `epc` started that sits in a worktree outside the layout."""
    root, rows = ws.root.resolve(), []
    for repo, entries in listed.items():
        primary = layout.path(ws, repo)
        for record in layout.records(ws, repo):
            entry = entry_of(entries, record.recorded)
            if record.gone or entry is None or entry.branch is None:
                continue
            inside = root in record.path.parents
            if inside and layout.laid_out(ws, record.path.relative_to(root).parts)[0] == repo:
                continue
            if branch_config(primary, entry.branch, worktree.START_KEY) is None:
                continue
            try:
                worktree.check_moved(ws, repo, entry.branch)
            except Failure as error:
                rows.append(Row(record_path(root, record), [str(error)]))
    return rows


def lost_text(ws: layout.Workspace, repo: str, record: layout.Record) -> str:
    """What is wrong with a worktree whose folder does not name git's record of it."""
    if not record.path.is_dir():
        return "its folder is gone; run `epc doctor`"
    if os.path.lexists(record.path / ".git"):
        return "its .git file does not name git's record of it; run `epc doctor`"
    git = f"git -C {shlex.quote(str(layout.path(ws, repo)))} worktree repair"
    # The repair takes each recorded folder, another repository's too.
    # Given the folder that lost its file, git repairs it and still exits 1.
    step = work.shared_line(ws) or f"run `{git}`"
    return f"its .git file is gone; {step}"


def record_path(root: Path, record: layout.Record) -> str:
    """The path git records, relative to root where it is inside."""
    inside = root in record.path.parents
    return os.path.relpath(record.path, root) if inside else str(record.path)


def list_worktrees(cwd: str | Path | None = None) -> int:
    """Prints the orchestrator's name, primary checkouts, feature folders,
    then "checkouts in trouble" and "other orchestrators".
    Paths are relative to the workspace root; a worktree outside the layout stays out
    unless its folder is gone or it holds a feature `epc` started."""
    ws = worktree.load(cwd)
    rel = ws.root.resolve()
    primaries = [repo for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()]
    listed = {repo: worktree.worktrees(layout.path(ws, repo)) for repo in primaries}
    held, troubled = {}, []
    places = [p for p in layout.checkouts(ws) if p.kind != "primary" and p.folder]
    for place in places:
        assert place.root is not None
        entry = entry_of(listed.get(repo_of(place), ()), place.root)
        trouble = trouble_of(ws, place, entry) if entry else None
        if trouble:
            troubled.append(("  ", Row(os.path.relpath(place.root, rel), [trouble])))
        else:
            held.setdefault(place.folder, []).append(place)
    troubled += [("  ", row) for row in moved_rows(ws, listed)]
    resolved = work.feature_folders(ws, listed)
    features, unresolved, apart = [], [], []
    for folder in sorted(held):
        if folder in resolved:
            reason = resolved[folder]
            # Where a repo has the folder's branch, another's detached worktree there is the user's.
            if reason == work.no_branch(folder) and any(
                worktree.has_branch(layout.path(ws, repo), folder) for repo in primaries
            ):
                reason = None
        elif any(place.task is not None and place.kind == "task" for place in held[folder]):
            reason = folder_feature(ws, folder, held[folder])
        else:
            continue
        if reason:
            rows, _ = folder_rows(
                ws, None, [place for place in held[folder] if place.task is not None], listed
            )
            unresolved.append(("  ", Row(folder, [reason])))
            unresolved += [("    ", row) for row in rows]
            continue
        rows, aside = folder_rows(ws, folder, held[folder], listed)
        apart += [("  ", row) for row in aside]
        if not rows:
            continue
        features.append((folder, rows))
    gone = [
        ("  ", Row(record_path(rel, record), [lost_text(ws, repo, record)]))
        for repo in primaries
        for record in layout.missed_worktrees(ws, repo)
    ]
    lines = [layout.PRIMARY] + [
        (
            "  ",
            Row(
                os.path.relpath(os.path.realpath(layout.path(ws, repo)), rel),
                [primary_branch(listed[repo], ws, repo)],
            ),
        )
        for repo in primaries
    ]
    for branch, rows in sorted(features, key=lambda found: found[0]):
        lines += [branch] + [("  ", row) for row in rows]
    if unresolved or apart or troubled or gone:
        lines += [TROUBLE] + unresolved + apart + troubled + gone
    others = other_rows(ws)
    if others:
        lines += [OTHERS] + [("  ", row) for row in others]
    named = orchestrator_line(ws)
    if named is not None:
        lines.insert(0, named)
    shown = [line for line in lines if not isinstance(line, str)]
    pull_requests([row for _, row in shown])
    upstream_pulls(ws, [row for _, row in shown])
    width = max((len(indent + row.path) for indent, row in shown), default=0)
    for line in lines:
        if isinstance(line, str):
            print(line)
        else:
            indent, row = line
            print(f"{(indent + row.path).ljust(width)}  {', '.join(row.fields)}".rstrip())
    return 0


def primary_branch(listed: list[worktree.Listed], ws: layout.Workspace, repo: str) -> str:
    entry = entry_of(listed, layout.path(ws, repo))
    return entry.branch if entry and entry.branch else "detached"
