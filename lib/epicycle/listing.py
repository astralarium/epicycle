# ty: ignore
# ruff: noqa: ANN001, ANN201
"""`epc worktree list`: a workspace's checkouts at a glance."""

from __future__ import annotations

import contextlib
import os

from . import layout
from . import sync
from . import worktree
from .layout import TASK
from .layout import folder_task
from .workspace import Failure
from .workspace import git

# FIELD separates a trailer from its summary, ENTRY the log entries; git()'s strip keeps both.
FIELD, ENTRY = "\x00", "\x02"
TROUBLE = "checkouts in trouble"


def base_ref(primary, repo, branch):
    """Returns (name, ref) of the feature's base: its epicycleBase,
    else, where that is unset or names no branch, the branch the feature merges into."""
    base = worktree.branch_config(primary, branch, worktree.BASE_KEY)
    if base is not None:
        with contextlib.suppress(Failure):
            return worktree.base_of(primary, repo, base)
    name, ref, _ = worktree.landing(primary, repo)
    return name, ref


def last_task(primary, base, branch):
    """Returns (task, summary) of the newest task commit, or None.
    Skips the commits of a merged branch."""
    log = git(
        "log",
        "--first-parent",
        "--no-show-signature",
        "--format=%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
        f"{base}..refs/heads/{branch}",
        cwd=primary,
    )
    for entry in log.split(ENTRY):
        tasks, _, summary = entry.strip("\n").partition(FIELD)
        task = next(
            (task.strip() for task in tasks.split(",") if TASK.fullmatch(task.strip())), None
        )
        if task:
            return task, summary
    return None


def ahead(primary, base, rev):
    return int(git("rev-list", "--count", f"{base}..{rev}", cwd=primary))


def feature_fields(primary, repo, branch):
    try:
        name, ref = base_ref(primary, repo, branch)
        found = last_task(primary, ref, branch)
        landed = f"task {found[0]}: {found[1]}" if found else "no task landed"
        return [landed, f"{ahead(primary, ref, f'refs/heads/{branch}')} ahead of {name}"]
    except Failure as error:
        return [str(error)]


def task_fields(primary, entry, feature):
    held = entry.branch or "detached"
    if feature is None:
        return [held]
    try:
        count = ahead(primary, f"refs/heads/{feature}", entry.head)
    except Failure as error:
        return [str(error)]
    return [held, f"{count} ahead of {feature}"]


def task_order(folder):
    """Sorts decimal parts by value, other parts as text.
    A folder outside the task form sorts last."""
    task = folder_task(folder)
    repo, number = task.split("#") if task else ("", folder)
    parts = tuple(
        (0, int(part), "") if part.isdecimal() else (1, 0, part) for part in number.split(".")
    )
    return task is None, repo, parts


class Row:
    """One checkout: path relative to the workspace root; fields print comma-separated;
    lookup, (primary, repo, branch) for a feature worktree, adds its PR to the fields."""

    def __init__(self, path, fields, lookup=None) -> None:
        self.path, self.fields, self.lookup = path, fields, lookup


def branch_folders(ws, primaries):
    out = set()
    for repo in primaries:
        for branch in git(
            "for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=layout.path(ws, repo)
        ).splitlines():
            kind, _, rest = branch.partition("/")
            for name in (branch, rest.rpartition("/")[0]) if kind == "task" else (branch,):
                with contextlib.suppress(layout.LayoutError):
                    out.add(layout.branch_folder(name))
    return out


def entry_of(listed, root):
    return next((item for item in listed if item.path == os.path.realpath(root)), None)


def of_task(branch, place):
    kind, _, rest = branch.partition("/")
    feature, _, task = rest.rpartition("/")
    if kind != "task" or task != place.task:
        return False
    try:
        return layout.branch_folder(feature) == place.folder
    except layout.LayoutError:
        return False


def folder_rows(ws, branch, places, listed):
    """Returns (rows, task rows holding another branch than the task branch).
    branch None: task folders only, no single branch takes the folder."""
    rel = ws.root.resolve()
    order = list(ws.repos)
    rows, apart = [], []
    own = sorted(
        (p for p in places if p.task is None), key=lambda p: (p.kind == "peer", order.index(p.repo))
    )
    for place in own:
        path = os.path.relpath(place.root, rel)
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
            continue
        primary = layout.path(ws, place.repo)
        entry = entry_of(listed.get(place.repo, ()), place.root)
        detached = ["detached"] if entry is not None and entry.branch is None else []
        rows.append(
            Row(
                path,
                detached + feature_fields(primary, place.repo, branch),
                (primary, place.repo, branch),
            )
        )
    tasks = sorted(
        (p for p in places if p.task is not None),
        key=lambda p: (task_order(p.task), order.index(p.repo)),
    )
    for place in tasks:
        path = os.path.relpath(place.root, rel)
        entry = entry_of(listed.get(place.repo, ()), place.root)
        named = worktree.task_branch(branch, place.task) if branch is not None else None
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
        elif entry is None:
            continue
        elif branch is not None and entry.branch not in (None, named):
            apart.append(Row(path, [f"holds {entry.branch} in place of {named}"]))
        elif branch is None and entry.branch is not None and not of_task(entry.branch, place):
            rows.append(Row(path, [f"holds {entry.branch}, of another task folder"]))
        else:
            rows.append(Row(path, task_fields(layout.path(ws, place.repo), entry, branch)))
    return rows, apart


def pull_requests(rows) -> None:
    """Appends each feature row's open PR to its fields."""
    from . import provider

    asked = [row for row in rows if row.lookup]
    heads = []
    for row in asked:
        primary, repo, branch = row.lookup
        base = None
        with contextlib.suppress(Failure):
            base = base_ref(primary, repo, branch)[0]
        heads.append((primary, branch, base))
    for row, pull in zip(asked, provider.open_pulls(heads)):
        if pull is not None:
            ready = "draft" if pull.state == "draft" else "ready"
            row.fields.append(f"PR #{pull.number} {ready} into {pull.base}")


def folder_feature(ws, folder, places):
    """Returns (branch, None) or (None, why)."""
    found = {
        worktree.folder_branch(layout.path(ws, place.repo), folder)
        for place in places
        if place.task is not None and place.kind == "task"
    }
    if len(found) == 1 and None not in found:
        return next(iter(found)), None
    return None, sync.no_one_branch(folder)


def list_worktrees(cwd=None) -> int:
    """Prints primary checkouts, feature folders, then "checkouts in trouble".
    Paths are relative to the workspace root; worktrees outside the layout stay out."""
    ws = worktree.load(cwd)
    rel = ws.root.resolve()
    primaries = [repo for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()]
    listed = {repo: worktree.worktrees(layout.path(ws, repo)) for repo in primaries}
    held = {}
    for place in layout.checkouts(ws):
        if place.kind != "primary" and place.folder:
            held.setdefault(place.folder, []).append(place)
    resolved, named = sync.feature_folders(ws, listed), branch_folders(ws, primaries)
    features, unresolved, apart = [], [], []
    for folder in sorted(held):
        if folder in resolved:
            branch, reason = resolved[folder]
        elif any(place.task is not None and place.kind == "task" for place in held[folder]):
            branch, reason = folder_feature(ws, folder, held[folder])
        else:
            continue
        if folder not in named:
            continue
        if branch is None:
            rows, _ = folder_rows(
                ws, None, [place for place in held[folder] if place.task is not None], listed
            )
            unresolved.append(("  ", Row(folder, [reason.replace(str(rel) + os.sep, "")])))
            unresolved += [("    ", row) for row in rows]
            continue
        rows, aside = folder_rows(ws, branch, held[folder], listed)
        apart += [("  ", row) for row in aside]
        if not rows:
            continue
        features.append((branch, rows))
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
    if unresolved or apart:
        lines += [TROUBLE] + unresolved + apart
    shown = [line for line in lines if not isinstance(line, str)]
    pull_requests([row for _, row in shown])
    width = max((len(indent + row.path) for indent, row in shown), default=0)
    for line in lines:
        if isinstance(line, str):
            print(line)
        else:
            indent, row = line
            print(f"{(indent + row.path).ljust(width)}  {', '.join(row.fields)}".rstrip())
    return 0


def primary_branch(listed, ws, repo):
    entry = entry_of(listed, layout.path(ws, repo))
    return entry.branch if entry and entry.branch else "detached"
