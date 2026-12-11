"""`epc worktree list`: a workspace's checkouts at a glance.

Prints the primary checkouts, then each feature folder: its branch, and per repo the path, the
last landed task (the newest `Task: <repo>#<n>.<k>` trailer of the first-parent commits ahead of
the base), the commits ahead of its base and its open PR by a trusted author through the provider
seam; then its peers and its open task folders, under the branch taking the folder where the
feature has no folder of its own; then, under "checkouts in trouble", each layout folder no one
branch takes, with the reason and its task folders, and each task worktree holding a branch in
place of its task branch. A layout folder is one a local branch takes or a local task branch's
feature branch names. Paths are relative to the workspace root; a worktree outside the layout
stays out.
"""

import contextlib
import os

from . import layout, sync, worktree
from .layout import TASK, folder_task
from .workspace import Failure, git

# FIELD separates a trailer from its summary, ENTRY the log entries; git()'s strip keeps both.
FIELD, ENTRY = "\x00", "\x02"
TROUBLE = "checkouts in trouble"


def base_ref(primary, repo, branch):
    """(the name, the ref) of the base of the feature branch: its epicycleBase, else, where that is
    unset or names no branch, the branch it lands on."""
    base = worktree.branch_config(primary, branch, worktree.BASE_KEY)
    if base is not None:
        with contextlib.suppress(Failure):
            return worktree.base_of(primary, repo, base)
    name, ref, _ = worktree.landing(primary, repo)
    return name, ref


def last_task(primary, base, branch):
    """(task, summary) of the newest first-parent commit of base..branch carrying a Task trailer of
    the task id's form, a merged branch's commits being another feature's; None for none."""
    log = git("log", "--first-parent", "--no-show-signature",
              "--format=%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
              f"{base}..refs/heads/{branch}", cwd=primary)
    for entry in log.split(ENTRY):
        tasks, _, summary = entry.strip("\n").partition(FIELD)
        task = next((task.strip() for task in tasks.split(",") if TASK.fullmatch(task.strip())), None)
        if task:
            return task, summary
    return None


def ahead(primary, base, rev):
    """The count of commits of base..rev."""
    return int(git("rev-list", "--count", f"{base}..{rev}", cwd=primary))


def feature_fields(primary, repo, branch):
    """The last landed task and the commits ahead of the base of repo's worktree of the feature branch."""
    try:
        name, ref = base_ref(primary, repo, branch)
        found = last_task(primary, ref, branch)
        landed = f"task {found[0]}: {found[1]}" if found else "no task landed"
        return [landed, f"{ahead(primary, ref, f'refs/heads/{branch}')} ahead of {name}"]
    except Failure as error:
        return [str(error)]


def task_fields(primary, entry, feature):
    """The branch and the commits ahead of the feature branch of a task worktree; the branch alone
    where feature is None."""
    held = entry.branch or "detached"
    if feature is None:
        return [held]
    try:
        count = ahead(primary, f"refs/heads/{feature}", entry.head)
    except Failure as error:
        return [str(error)]
    return [held, f"{count} ahead of {feature}"]


def task_order(folder):
    """Sort key of a task folder: its task id's repo, then its dot-separated parts, decimal numbers
    by value, the rest as text; a folder outside the form after them, by its parts."""
    task = folder_task(folder)
    repo, number = (task.split("#") if task else ("", folder))
    parts = tuple((0, int(part), "") if part.isdecimal() else (1, 0, part) for part in number.split("."))
    return task is None, repo, parts


class Row:
    """One checkout: its path and what to print after it.

    path    relative to the workspace root
    fields  each printed, separated by commas
    lookup  (primary, repo, branch) of a feature worktree whose PR joins its fields; None for none
    """

    def __init__(self, path, fields, lookup=None):
        self.path, self.fields, self.lookup = path, fields, lookup


def branch_folders(ws, primaries):
    """The folder of each local branch of the repos of primaries, and of the feature branch each
    local task branch names."""
    out = set()
    for repo in primaries:
        for branch in git("for-each-ref", "--format=%(refname:short)", "refs/heads",
                          cwd=layout.path(ws, repo)).splitlines():
            kind, _, rest = branch.partition("/")
            for name in (branch, rest.rpartition("/")[0]) if kind == "task" else (branch,):
                with contextlib.suppress(layout.LayoutError):
                    out.add(layout.branch_folder(name))
    return out


def entry_of(listed, root):
    """The Listed of the worktree at root. listed: the Listed of each worktree of its repo."""
    return next((item for item in listed if item.path == os.path.realpath(root)), None)


def of_task(branch, place):
    """Whether branch is the task branch of place's task folder."""
    kind, _, rest = branch.partition("/")
    feature, _, task = rest.rpartition("/")
    if kind != "task" or task != place.task:
        return False
    try:
        return layout.branch_folder(feature) == place.folder
    except layout.LayoutError:
        return False


def folder_rows(ws, branch, places, listed):
    """(the Row of each checkout of the branch folder, then of each of its task folders; the Row of
    each task worktree holding a branch in place of its task branch). branch: the folder's feature
    branch; None, for task folders alone, where no one branch takes the folder."""
    rel = ws.root.resolve()
    order = list(ws.repos)
    rows, apart = [], []
    own = sorted((p for p in places if p.task is None), key=lambda p: (p.kind == "peer", order.index(p.repo)))
    for place in own:
        path = os.path.relpath(place.root, rel)
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
            continue
        primary = layout.path(ws, place.repo)
        entry = entry_of(listed.get(place.repo, ()), place.root)
        detached = ["detached"] if entry is not None and entry.branch is None else []
        rows.append(Row(path, detached + feature_fields(primary, place.repo, branch), (primary, place.repo, branch)))
    tasks = sorted((p for p in places if p.task is not None), key=lambda p: (task_order(p.task), order.index(p.repo)))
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


def pull_requests(rows):
    """Adds each feature row's open PR to its fields."""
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
    """(the feature branch, None) of the branch folder holding task folders alone: the one branch
    taking the folder in each repo of its task worktrees; (None, why) for none or several."""
    found = {worktree.folder_branch(layout.path(ws, place.repo), folder) for place in places
             if place.task is not None and place.kind == "task"}
    if len(found) == 1 and None not in found:
        return next(iter(found)), None
    return None, sync.no_one_branch(folder)


def list_worktrees(cwd=None):
    """Prints the checkouts of the workspace holding cwd (default: the current directory)."""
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
            rows, _ = folder_rows(ws, None, [place for place in held[folder] if place.task is not None], listed)
            unresolved.append(("  ", Row(folder, [reason.replace(str(rel) + os.sep, "")])))
            unresolved += [("    ", row) for row in rows]
            continue
        rows, aside = folder_rows(ws, branch, held[folder], listed)
        apart += [("  ", row) for row in aside]
        if not rows:
            continue
        features.append((branch, rows))
    lines = [layout.PRIMARY] + [("  ", Row(os.path.relpath(os.path.realpath(layout.path(ws, repo)), rel),
                                          [primary_branch(listed[repo], ws, repo)])) for repo in primaries]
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
    """The branch of repo's primary checkout. listed: the Listed of each worktree of repo."""
    entry = entry_of(listed, layout.path(ws, repo))
    return entry.branch if entry and entry.branch else "detached"
