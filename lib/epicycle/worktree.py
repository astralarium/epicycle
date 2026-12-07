"""`epc worktree add` and `epc worktree remove`: feature and task worktrees at the layout's paths,
each with its setup run after its creation and its teardown before its removal.

A feature worktree sits at <ws>/<branch folder>/<repo> on its branch, created from its base after
a fetch; its base and plan doc go to the branch's config. A task worktree sits at
<ws>/.tasks/<branch folder>/<task>/<repo> on task/<feature branch>/<task>, created from the
feature branch's head. Git names each worktree after its branch folder, a task's adding the task.
A feature goes once origin's default branch and its base hold its commits, a task once its
feature branch holds them; each goes with its branch and the folders it leaves empty.
"""

import contextlib
import os
import subprocess
import sys
from pathlib import Path

from . import config, hooks, launcher, layout, workspace
from .workspace import Failure, git

# Branch config keys of a feature: the branch it was cut from and merges into, its plan doc.
BASE_KEY = "epicycleBase"
PLAN_KEY = "epicyclePlan"
# The folder beside a new worktree's place where git creates it under its worktree name.
STAGE = ".epicycle-add"


def task_branch(feature, task):
    return f"task/{feature}/{task}"


def worktree_name(branch, task=None):
    """Git's name of the worktree: the branch folder, a task's followed by -<task>."""
    folder = layout.branch_folder(branch)
    return folder if task is None else f"{folder}-{task}"


def has_ref(primary, ref):
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=primary, capture_output=True,
                          env=config.project_env()).returncode == 0


def default_base(primary, repo):
    """(the default branch of origin, its ref) in the checkout at primary."""
    found = hooks.default_branch("origin", cwd=primary)
    if not found:
        raise Failure(f"cannot read the default branch of the origin of {primary}; set it: "
                      f"git -C {primary} remote set-head origin --auto")
    if not has_ref(primary, f"refs/remotes/origin/{found}"):
        raise Failure(f"the origin of {repo} holds no branch {found}, its default branch")
    return found, f"refs/remotes/origin/{found}"


def base_of(primary, repo, ref):
    """(the base's branch name, the revision a branch is created from) of the base ref in primary,
    a branch name or origin/<name>. Origin's default branch starts from origin's ref, whose local
    copy only fast-forwards; any other branch from the local one, unless origin's ref holds it."""
    ref = ref.removeprefix("refs/heads/")
    ref = "origin/" + ref[len("refs/remotes/origin/"):] if ref.startswith("refs/remotes/origin/") else ref
    named = ref[len("origin/"):]
    if ref.startswith("origin/") and has_ref(primary, f"refs/remotes/origin/{named}"):
        return named, f"refs/remotes/origin/{named}"
    name, local, remote = ref, f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"
    held = [found for found in (local, remote) if has_ref(primary, found)]
    if not held:
        raise Failure(f"the base {ref} names no branch of {repo}: neither a local branch nor one of origin")
    if len(held) == 1:
        return name, held[0]
    if name == hooks.default_branch("origin", cwd=primary) or is_ancestor(primary, local, remote):
        return name, remote
    return name, local


def is_ancestor(primary, older, newer):
    return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=primary, capture_output=True,
                          env=config.project_env()).returncode == 0


def branch_config(primary, branch, key):
    """The value of branch.<branch>.<key> in the repo of primary; None where unset."""
    run = subprocess.run(["git", "config", "--get", f"branch.{branch}.{key}"], cwd=primary, capture_output=True,
                         text=True, env=config.project_env())
    return run.stdout.strip() if run.returncode == 0 else None


def held_config(ws, branch, key):
    """The value of branch.<branch>.<key> in the first repo of ws whose primary holds it; None for none."""
    for repo in ws.repos:
        primary = layout.path(ws, repo)
        if (primary / ".git").is_dir():
            value = branch_config(primary, branch, key)
            if value is not None:
                return value
    return None


def checked_out(primary, branch):
    """The path of the worktree of the repo of primary that has branch checked out; None for none."""
    path = None
    for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


def check_name(primary, name):
    """Refuses git's worktree name name where the repo of primary already holds a worktree of that name."""
    admin = layout.common_dir(layout.gitdir_of(primary)) / "worktrees" / name
    if admin.exists():
        try:
            held = Path((admin / "gitdir").read_text(encoding="utf-8").strip()).parent
        except (OSError, ValueError):
            held = admin
        raise Failure(f"git's worktree name {name} is taken in {primary} by {held}; remove that worktree, or "
                      f"prune a stale one: git -C {primary} worktree prune")


class Plan:
    """One worktree to add.

    repo     the repo's name
    primary  its primary checkout
    target   the worktree's path
    branch   the branch it checks out
    name     git's name of the worktree
    start    the revision a new branch is created from; None to take the existing branch
    config   branch config key -> value to write
    """

    def __init__(self, repo, primary, target, branch, name, start=None, config=None):
        self.repo, self.primary, self.target, self.branch = repo, primary, target, branch
        self.name, self.start, self.config = name, start, config or {}


def chosen_repos(ws, repos, cwd):
    """The repos named, each listed in ws with its primary checkout present; without any, the repo
    holding cwd, else the one repo of ws."""
    if not repos:
        held = layout.place(ws, cwd).repo
        if held:
            repos = [held]
        elif len(ws.repos) == 1:
            repos = list(ws.repos)
        else:
            raise Failure(f"takes --repo <name> outside a checkout of a workspace of several repos: "
                          f"{', '.join(ws.repos) or 'none listed'}")
    out = []
    for repo in dict.fromkeys(repos):
        if repo not in ws.repos:
            raise Failure(f"the workspace holds no repo {repo}; it holds {', '.join(ws.repos) or 'none'}")
        if not (layout.path(ws, repo) / ".git").is_dir():
            raise Failure(f"the primary checkout of {repo} is missing at {layout.path(ws, repo)}")
        out.append(repo)
    return out


def check_branch(branch, primary):
    run = subprocess.run(["git", "check-ref-format", "--branch", branch], cwd=primary, capture_output=True,
                         env=config.project_env())
    if run.returncode != 0:
        raise Failure(f"{branch!r} is no valid branch name")


def existing(primary, repo, branch, name, target):
    """The Plan of the worktree taking repo's existing local branch; refuses one checked out."""
    held = checked_out(primary, branch)
    if held:
        raise Failure(f"{branch} of {repo} is checked out in {held}")
    return Plan(repo, primary, target, branch, name)


def feature_plan(ws, repo, branch, base, plan_doc):
    """The Plan of repo's feature worktree on branch, after a fetch of origin. An existing local
    branch is taken as it is; its config takes plan_doc, and base where it holds none, refusing a
    different held base. A new branch starts from base, else the base another repo of ws holds for
    the branch where this repo holds it too, else origin's default branch; it takes plan_doc, else
    the plan another repo holds. Refuses a new branch origin holds."""
    primary = layout.path(ws, repo)
    check_branch(branch, primary)
    target = layout.path(ws, repo, branch)
    git("fetch", "-q", "--prune", "origin", cwd=primary)
    name = worktree_name(branch)
    if has_ref(primary, f"refs/heads/{branch}"):
        plan = existing(primary, repo, branch, name, target)
        if base is not None:
            found, held = base_of(primary, repo, base)[0], branch_config(primary, branch, BASE_KEY)
            if held is not None and held != found:
                raise Failure(f"{branch} of {repo} holds the base {held}; it keeps it")
            plan.config[BASE_KEY] = found
        if plan_doc is not None:
            plan.config[PLAN_KEY] = plan_doc
        return plan
    if has_ref(primary, f"refs/remotes/origin/{branch}"):
        raise Failure(f"the origin of {repo} holds a branch {branch}; name the feature another branch")
    held = held_config(ws, branch, BASE_KEY) if base is None else None
    if base is not None:
        found = base_of(primary, repo, base)
    elif held is not None and any(has_ref(primary, f"refs/{kind}/{held}") for kind in ("heads", "remotes/origin")):
        found = base_of(primary, repo, held)
    else:
        found = default_base(primary, repo)
    plan_doc = plan_doc if plan_doc is not None else held_config(ws, branch, PLAN_KEY)
    settings = {BASE_KEY: found[0], **({PLAN_KEY: plan_doc} if plan_doc is not None else {})}
    return Plan(repo, primary, target, branch, name, start=found[1], config=settings)


def task_plan(ws, repo, feature, task):
    """The Plan of repo's task worktree on task/<feature>/<task>: the existing task branch as it
    is, else a new one from the feature branch's head."""
    primary = layout.path(ws, repo)
    branch = task_branch(feature, task)
    check_branch(branch, primary)
    target = layout.path(ws, repo, feature, task)
    name = worktree_name(feature, task)
    if has_ref(primary, f"refs/heads/{branch}"):
        return existing(primary, repo, branch, name, target)
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(f"{repo} holds no branch {feature}; add the feature first: "
                      f"epc worktree add {feature} --repo {repo}")
    return Plan(repo, primary, target, branch, name, start=f"refs/heads/{feature}")


def create(plan):
    """Adds the worktree of plan: git creates it under its worktree name in a stage folder beside
    its place, then moves it there, keeping the name."""
    stage = plan.target.parent / STAGE
    made = [folder for folder in (*reversed(stage.parents), stage) if not folder.exists()]
    stage.mkdir(parents=True, exist_ok=True)
    staged = stage / plan.name
    try:
        if plan.start is None:
            git("worktree", "add", "-q", str(staged), plan.branch, cwd=plan.primary)
        else:
            git("worktree", "add", "-q", "--no-track", "-b", plan.branch, str(staged), plan.start, cwd=plan.primary)
        git("worktree", "move", str(staged), str(plan.target), cwd=plan.primary)
    finally:
        for folder in reversed(made):
            with contextlib.suppress(OSError):
                folder.rmdir()
        with contextlib.suppress(OSError):
            stage.rmdir()


def add(branch, repos=(), base=None, plan_doc=None, task=None, cwd=None):
    """Adds the feature worktree of branch in each repo of repos, or with task the task worktree of
    the feature branch, then runs each one's setup. Every refusal comes before any worktree is
    added; a failing setup keeps its worktree and exits 1."""
    cwd = Path(cwd or Path.cwd())
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(launcher.CONVERT)
    ws = config.load_workspace(root)
    chosen = chosen_repos(ws, list(repos), cwd)
    if task is not None:
        if len(chosen) > 1:
            raise Failure(f"a task changes one repo; name one of {', '.join(chosen)}")
        if base is not None or plan_doc is not None:
            raise Failure("a task starts from its feature branch's head; --base and --plan name a feature's")
        plans = [task_plan(ws, chosen[0], branch, task)]
    else:
        plans = [feature_plan(ws, repo, branch, base, plan_doc) for repo in chosen]
    taken = [str(plan.target) for plan in plans if plan.target.exists() or plan.target.is_symlink()]
    if taken:
        raise Failure(f"{', '.join(taken)} exists")
    for plan in plans:
        check_name(plan.primary, plan.name)
    failed = []
    for plan in plans:
        try:
            create(plan)
        except Failure as error:
            failed.append(str(error))
            break
        for key, value in plan.config.items():
            git("config", f"branch.{plan.branch}.{key}", value, cwd=plan.primary)
        base = plan.config.get(BASE_KEY) if task is None else branch
        how = f"the new branch {plan.branch} from {base}" if plan.start else plan.branch
        print(f"epc: added {plan.target} on {how}")
        sys.stdout.flush()
        try:
            workspace.setup(ws, plan.repo, plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix it, then rerun the setup there")
    if failed:
        raise Failure("; ".join(failed))
    return 0


class Listed:
    """A worktree as `git worktree list --porcelain` gives it, a folder deleted by hand included.

    path    its real path
    branch  its branch; None where detached
    head    its HEAD commit
    locked  whether git holds it locked
    """

    def __init__(self, entry):
        self.path = os.path.realpath(entry["worktree"])
        self.branch = entry["branch"].removeprefix("refs/heads/") if "branch" in entry else None
        self.head, self.locked = entry.get("HEAD"), "locked" in entry


def worktrees(primary):
    """The Listed of each worktree of the repo of primary."""
    out, entry = [], {}
    for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines() + [""]:
        if not line:
            if entry:
                out.append(Listed(entry))
            entry = {}
            continue
        key, _, value = line.partition(" ")
        entry[key] = value
    return out


class Removal:
    """One worktree to remove.

    repo     the repo's name
    primary  its primary checkout
    target   the worktree's path
    branch   the branch it goes with
    present  whether its folder exists; git lists a folder deleted by hand until a prune
    """

    def __init__(self, repo, primary, target, branch, present):
        self.repo, self.primary, self.target, self.branch, self.present = repo, primary, target, branch, present


def landed_refs(primary, repo, feature, task):
    """(the refs holding the commits of a landed worktree, how to name them): a task's feature
    branch; a feature's origin default branch and its base, an unset base reading as the default
    branch."""
    if task is not None:
        if not has_ref(primary, f"refs/heads/{feature}"):
            raise Failure(f"{repo} holds no branch {feature}, the feature of task {task}")
        return [f"refs/heads/{feature}"], feature
    default, ref = default_base(primary, repo)
    base = branch_config(primary, feature, BASE_KEY) or default
    refs = [ref] + [found for found in (f"refs/heads/{base}", f"refs/remotes/origin/{base}") if has_ref(primary, found)]
    return refs, f"origin/{default}" if base == default else f"origin/{default} and its base {base}"


def checked_out_submodules(target):
    """The paths of the submodules checked out in the worktree at target, which git worktree remove
    refuses."""
    out = []
    for line in git("ls-files", "--stage", cwd=target).splitlines():
        mode, _, rest = line.partition(" ")
        path = rest.partition("\t")[2]
        if mode == "160000" and (target / path / ".git").exists():
            out.append(path)
    return out


def removal(ws, repo, feature, task, listed):
    """The Removal of repo's worktree of feature, or with task of the feature's task; None where
    the folder holds none. listed: the Listed of each worktree of repo. Refuses a worktree holding
    another branch, uncommitted changes, a lock or checked-out submodules; a feature whose HEAD or
    branch holds commits outside origin's default branch and its base; a task whose HEAD sits
    outside its feature branch, a squash leaving its branch unmerged."""
    primary = layout.path(ws, repo)
    target = layout.path(ws, repo, feature, task)
    branch = feature if task is None else task_branch(feature, task)
    found = next((entry for entry in listed if entry.path == os.path.realpath(target)), None)
    if found is None:
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} is no worktree of {repo}")
        return None
    if found.branch is not None and found.branch != branch:
        raise Failure(f"{target} has {found.branch} checked out in place of {branch}")
    present = target.is_dir()
    if found.locked:
        raise Failure(f"git holds {target} locked; unlock it: git -C {primary} worktree unlock {target}")
    if present and git("status", "--porcelain", cwd=target):
        raise Failure(f"{target} holds uncommitted changes; commit or discard them")
    held = checked_out_submodules(target) if present else []
    if held:
        raise Failure(f"{target} holds the checked-out submodules {', '.join(held)}; deinit them: "
                      f"git -C {target} submodule deinit --all")
    if task is None:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    refs, holders = landed_refs(primary, repo, feature, task)
    revs = [found.head] if task is not None else [found.head, f"refs/heads/{branch}"]
    revs = [rev for rev in revs if rev and has_ref(primary, rev)]
    if revs and git("rev-list", "--max-count=1", *revs, "--not", *refs, cwd=primary):
        if task is not None:
            raise Failure(f"task {task} of {repo} has yet to land: its HEAD sits outside {holders}")
        raise Failure(f"{branch} of {repo} holds commits outside {holders}; merge them first")
    if task is not None and has_ref(primary, f"refs/heads/{branch}"):
        check_squashed(primary, repo, feature, task, branch)
    return Removal(repo, primary, target, branch, present)


def check_squashed(primary, repo, feature, task, branch):
    """Refuses a task branch whose changes its feature branch lacks: merging it into the feature
    yields a tree other than the feature's. A merge-tree git fails to run, git before 2.38 among
    them, refuses too, leaving the branch's deletion to the user."""
    run = subprocess.run(["git", "merge-tree", "--write-tree", f"refs/heads/{feature}", f"refs/heads/{branch}"],
                         cwd=primary, capture_output=True, text=True, env=config.project_env())
    if run.returncode == 1:
        raise Failure(f"the changes of task {task} conflict with {feature}; once {feature} holds them, delete "
                      f"its branch by hand: git -C {primary} branch -D {branch}")
    if run.returncode != 0:
        raise Failure(f"git merge-tree --write-tree {feature} {branch} exited {run.returncode} in {primary}; once "
                      f"{feature} holds the changes of task {task}, delete its branch by hand: "
                      f"git -C {primary} branch -D {branch}")
    if run.stdout.split("\n", 1)[0].strip() != git("rev-parse", f"refs/heads/{feature}^{{tree}}", cwd=primary):
        raise Failure(f"task {task} of {repo} has yet to land: {branch} holds changes outside {feature}")


def open_tasks(ws, feature, listed):
    """The path of each worktree git lists under the task folders of feature, a folder deleted by
    hand included. listed: repo -> the Listed of each of its worktrees."""
    folder = os.path.realpath(ws.root / layout.TASKS / layout.branch_folder(feature)) + os.sep
    return [Path(entry.path) for repo in listed for entry in listed[repo] if entry.path.startswith(folder)]


def drop(removal):
    """Removes the worktree of removal and its branch: a landed task's squash leaves it unmerged,
    so -D; git deletes its branch config with it."""
    if removal.present:
        git("worktree", "remove", str(removal.target), cwd=removal.primary)
    else:
        git("worktree", "prune", cwd=removal.primary)
    if has_ref(removal.primary, f"refs/heads/{removal.branch}"):
        git("branch", "-q", "-D", removal.branch, cwd=removal.primary)


def remove_empty(folder, root):
    """Removes folder and each folder above it below root, while each is empty."""
    for found in (folder, *folder.parents):
        if found == root or root not in found.parents:
            return
        try:
            found.rmdir()
        except OSError:
            return


def remove(branch, task=None, cwd=None):
    """Removes the feature worktree of branch in each repo, or with task the task worktree of the
    feature branch: runs each one's teardown, then removes it, its branch and the folders left
    empty. Every refusal comes before any worktree is removed; a failing teardown keeps its
    worktree and exits 1."""
    cwd = Path(cwd or Path.cwd())
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(launcher.CONVERT)
    ws = config.load_workspace(root)
    name = branch if task is None else task_branch(branch, task)
    folder = layout.path(ws, next(iter(ws.repos)), branch, task).parent if ws.repos else root
    listed = {repo: worktrees(layout.path(ws, repo)) for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()}
    refusals, removals = [], []
    if task is None:
        tasks = open_tasks(ws, branch, listed)
        if tasks:
            refusals.append(f"{branch} holds the task worktrees {', '.join(map(str, tasks))}; remove each first: "
                            f"epc worktree remove --task <task> {branch}")
    for repo in listed:
        try:
            found = removal(ws, repo, branch, task, listed[repo])
        except Failure as error:
            refusals.append(str(error))
            continue
        if found:
            removals.append(found)
    if refusals:
        raise Failure("; ".join(refusals))
    if not removals:
        raise Failure(f"{folder} holds no worktree of {name}")
    failed = []
    for plan in removals:
        try:
            workspace.teardown(ws, plan.repo, plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix it, then rerun epc worktree remove")
            continue
        try:
            drop(plan)
        except Failure as error:
            failed.append(str(error))
            continue
        print(f"epc: removed {plan.target} and its branch {plan.branch}")
        sys.stdout.flush()
    remove_empty(folder, ws.root)
    if failed:
        raise Failure("; ".join(failed))
    return 0
