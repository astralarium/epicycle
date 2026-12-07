"""`epc worktree list`: a workspace's checkouts at a glance.

Prints the primary checkouts, then each feature folder, grouped by the plan doc its branch config
names: its branch, and per repo the path, the last landed task (the newest `Task:` trailer of the
commits ahead of the base), the commits ahead of its base and its open PR through the provider
seam; then its peers and its open task folders; then each branch's folder whose worktrees hold
no one branch, with the reason. Paths are relative to the workspace root; a worktree outside
the layout stays out.
"""

import contextlib
import os
from concurrent.futures import ThreadPoolExecutor

from . import layout, provider, sync, worktree
from .workspace import Failure, git

# FIELD separates a trailer from its summary, ENTRY the log entries; git()'s strip keeps both.
FIELD, ENTRY = "\x00", "\x02"
NO_PLAN = "no plan"
UNRESOLVED = "folders of no one feature"
# Concurrent PR lookups.
LOOKUPS = 8


def base_ref(primary, repo, branch):
    """(the name, the ref) of the base of the feature branch: its epicycleBase, else the branch it
    lands on."""
    base = worktree.branch_config(primary, branch, worktree.BASE_KEY)
    if base is None:
        name, ref, _ = worktree.landing(primary, repo)
        return name, ref
    return worktree.base_of(primary, repo, base)


def last_task(primary, base, branch):
    """(task, summary) of the newest commit of base..branch carrying a Task trailer; None for none."""
    log = git("log", "--format=%(trailers:key=Task,valueonly,separator=%x2C)%x00%s%x02",
              f"{base}..refs/heads/{branch}", cwd=primary)
    for entry in log.split(ENTRY):
        task, _, summary = entry.strip("\n").partition(FIELD)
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
    """The branch and the commits ahead of the feature branch of a task worktree."""
    try:
        count = ahead(primary, f"refs/heads/{feature}", entry.head)
    except Failure as error:
        return [str(error)]
    return [entry.branch or "detached", f"{count} ahead of {feature}"]


class Row:
    """One checkout: its path and what to print after it.

    path    relative to the workspace root
    fields  each printed, separated by commas
    lookup  (primary, branch) of a feature worktree whose PR joins its fields; None for none
    """

    def __init__(self, path, fields, lookup=None):
        self.path, self.fields, self.lookup = path, fields, lookup


def branch_folders(ws, primaries):
    """The folder of each local branch of the repos of primaries."""
    out = set()
    for repo in primaries:
        for branch in git("for-each-ref", "--format=%(refname:short)", "refs/heads",
                          cwd=layout.path(ws, repo)).splitlines():
            with contextlib.suppress(layout.LayoutError):
                out.add(layout.branch_folder(branch))
    return out


def entry_of(listed, root):
    """The Listed of the worktree at root. listed: the Listed of each worktree of its repo."""
    return next((item for item in listed if item.path == os.path.realpath(root)), None)


def folder_rows(ws, folder, branch, places, listed):
    """The Row of each checkout of the feature folder, then of each of its task folders."""
    rel = ws.root.resolve()
    order = list(ws.repos)
    rows = []
    own = sorted((p for p in places if p.task is None), key=lambda p: (p.kind == "peer", order.index(p.repo)))
    for place in own:
        path = os.path.relpath(place.root, rel)
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
            continue
        primary = layout.path(ws, place.repo)
        rows.append(Row(path, feature_fields(primary, place.repo, branch), (primary, branch)))
    tasks = sorted((p for p in places if p.task is not None), key=lambda p: (p.task, order.index(p.repo)))
    for place in tasks:
        path = os.path.relpath(place.root, rel)
        entry = entry_of(listed.get(place.repo, ()), place.root)
        if place.kind == "peer":
            rows.append(Row(path, ["peer"]))
        elif entry is not None:
            rows.append(Row(path, task_fields(layout.path(ws, place.repo), entry, branch)))
    return rows


def pull_requests(rows):
    """Adds each feature row's open PR to its fields."""
    asked = [row for row in rows if row.lookup]
    with ThreadPoolExecutor(max_workers=LOOKUPS) as pool:
        found = list(pool.map(lambda row: provider.pull_request(*row.lookup), asked))
    for row, pull in zip(asked, found):
        if pull is not None:
            row.fields.append(str(pull))


def list_worktrees(cwd=None):
    """Prints the checkouts of the workspace holding cwd (default: the current directory)."""
    ws = worktree.load(cwd)
    rel = ws.root.resolve()
    primaries = [repo for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()]
    listed = {repo: worktree.worktrees(layout.path(ws, repo)) for repo in primaries}
    places = [place for place in layout.checkouts(ws) if place.kind != "primary" and place.folder]
    features, unresolved, named = {}, [], branch_folders(ws, primaries)
    for folder, (branch, reason) in sync.feature_folders(ws, listed).items():
        if branch is None:
            if folder in named:
                unresolved.append(Row(folder, [reason.replace(str(rel) + os.sep, "")]))
            continue
        held = [place for place in places if place.folder == folder]
        plan = worktree.held_config(ws, branch, worktree.PLAN_KEY) or NO_PLAN
        features.setdefault(plan, []).append((branch, folder_rows(ws, folder, branch, held, listed)))
    main = [Row(os.path.relpath(os.path.realpath(layout.path(ws, repo)), rel), [primary_branch(listed[repo], ws, repo)])
            for repo in primaries]
    groups = [(plan if plan == NO_PLAN else f"plan {plan}", sorted(features[plan], key=lambda f: f[0]))
              for plan in sorted(features, key=lambda plan: (plan == NO_PLAN, plan))]
    rows = main + [row for _, found in groups for _, folder in found for row in folder] + unresolved
    pull_requests(rows)
    width = max((len(row.path) for row in rows), default=0)

    def show(row, indent):
        print(f"{indent}{row.path.ljust(width)}  {', '.join(row.fields)}".rstrip())

    print("main")
    for row in main:
        show(row, "  ")
    for heading, found in groups:
        print(heading)
        for branch, folder in found:
            print(f"  {branch}")
            for row in folder:
                show(row, "    ")
    if unresolved:
        print(UNRESOLVED)
        for row in unresolved:
            show(row, "  ")
    return 0


def primary_branch(listed, ws, repo):
    """The branch of repo's primary checkout. listed: the Listed of each worktree of repo."""
    entry = entry_of(listed, layout.path(ws, repo))
    return entry.branch if entry and entry.branch else "detached"
