"""`epc sync`: brings a workspace's checkouts up to date, clears what has landed and reports what
differs on the code host.

Once each primary checkout has moved, compares its marked blocks with the kit's
(lib/epicycle/check.py): the kit its `epicycle.json` pins, else the workspace's; in the kit's own
repo, its working tree's blocks/. Each block that differs is a failure naming its fix.

Brings the disk to the workspace's config: first clones each listed repo whose primary checkout is
missing, with its shims and setup, and reports a checkout the config omits. In each repo with its
primary checkout: repairs the linked worktrees at the layout's places, as after a move of the
workspace; in a repo listing upstream, fetches it and asks the host to sync the fork's default
branch with upstream's, a refusal printing one note; fetches origin and fast-forwards the primary
checkout to the branch it tracks. Then rewrites the harness (lib/epicycle/harness.py) from the
primaries as they now stand. Then removes each feature folder whose branches all merged into
origin's default branch or their base as origin holds it (a repo without an origin: its local
branches), with its peers and landed task folders, as `epc worktree remove` does; a folder holding a
branch at its start commit, one without a start commit, or one tracking no branch of origin in a
repo with an origin, stays. Moves each clean peer of a feature folder left to origin's default branch and
deletes each version folder no pin names. On GitHub: refreshes the lists and status of each epic
whose feature's folder it removed, the epic of that feature's merged PR (lib/epicycle/epic.py);
writes nothing else but the forks' syncs, naming each mismatch with its fix: a task line, PR, base,
missing or open feature issue (lib/epicycle/tracking.py), an assignment (lib/epicycle/items.py),
another epic's lists. Its `epc:` lines report local work; the rest, each opening with its item or
branch, are the mismatches. Then adds and fetches each listed remote a primary lacks, reporting a
remote whose URL differs and one the config omits, changing neither, and makes origin gh's default
repo where a primary holds another remote and no remote is gh's default; gives each feature and task
folder made with the default peers the peers it lacks; and runs each repo's prune from its primary
checkout. A failure is reported and the rest runs, the failures closing the run in one `epc sync:`
line, exiting 1, with the fixes they name; a refused folder stays.
"""

import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import agent, config, epic, harness, hooks, items, launcher, layout, provider, tracking, workspace, worktree
from .workspace import Failure, git


def unused_versions(ws):
    """(each version folder of ws no pin names, the config of each checkout failing to read): a pin
    of ws, of a checkout at a place of the layout, of a linked worktree of a repo's primary checkout
    wherever it sits."""
    folder = Path(ws.root) / layout.VERSIONS
    if not folder.is_dir() or folder.is_symlink():
        return [], []
    roots = {found.root for found in layout.checkouts(ws)}
    roots |= {tree for repo in ws.repos for tree in layout.linked_worktrees(layout.path(ws, repo))}
    pins, unread = {ws.version}, []
    for root in sorted(roots):
        try:
            layout.read_config(root)
        except layout.LayoutError as error:
            unread.append(str(error))
        pins.add(launcher.read_pin(root)[0])
    return [entry for entry in sorted(folder.iterdir())
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in pins], unread


def repair(primary, places):
    """Runs git worktree repair in primary, naming each linked worktree at places; returns the failures."""
    run = subprocess.run(["git", "worktree", "repair", *map(str, places)], cwd=primary, capture_output=True,
                         text=True, env=config.project_env())
    for line in (run.stdout + run.stderr).strip().splitlines():
        print(f"epc: git worktree repair in {primary}: {line}")
    return [] if run.returncode == 0 else [f"git worktree repair exited {run.returncode} in {primary}"]


def update_primary(primary):
    """Fetches origin and fast-forwards the primary checkout at primary to the branch it tracks;
    returns the failures."""
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure as error:
        return [f"{error}; the removals run against the local refs"]
    upstream = subprocess.run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
                              cwd=primary, capture_output=True, text=True, env=config.project_env())
    if upstream.returncode != 0:
        return [f"the primary checkout {primary} tracks no branch; run "
                f"`git -C {shlex.quote(str(primary))} branch --set-upstream-to origin/<default branch>`"]
    try:
        before = git("rev-parse", "HEAD", cwd=primary)
        git("merge", "-q", "--ff-only", "@{upstream}", cwd=primary)
        moved = git("rev-parse", "HEAD", cwd=primary) != before
    except Failure as error:
        return [f"cannot fast-forward {primary} to {upstream.stdout.strip()}: {error}"]
    if moved:
        print(f"epc: fast-forwarded {primary} to {upstream.stdout.strip()}")
    return []


def sync_fork(ws, repo, primary, sessions):
    """In a repo listing upstream: fetches upstream, then asks the host serving origin to sync the
    fork's default branch with upstream's; a refused or failed sync prints one note. Returns the
    failures. sessions: the Session of each host asked."""
    entry = ws.repos[repo]
    if config.upstream(entry) is None:
        return []
    failed = []
    if config.UPSTREAM in git("remote", cwd=primary).splitlines():
        try:
            git("fetch", "-q", "--prune", config.UPSTREAM, cwd=primary)
        except Failure as error:
            failed.append(str(error))
    host, fork = provider.provider(config.origin(entry))
    if host is None:
        return failed
    branch, fix = None, f"sync the fork on its page on {host.name}"
    try:
        if host.name not in sessions:
            sessions[host.name] = provider.session_of(host)
        branch = sessions[host.name].default_branch(fork)
        if not branch:
            print(f"epc: kept the fork {fork} unsynced with upstream: the host names no default branch for the fork; {fix}")
            return failed
        sessions[host.name].sync_fork(fork, branch)
    except provider.HostError as error:
        # The note names a refused write; epc's exit stays sync's own.
        if str(error) in agent.REFUSED:
            agent.REFUSED.remove(str(error))
        print(f"epc: the host left {branch or 'the default branch'} of the fork {fork} unsynced with upstream: "
              f"{agent.answer(error)}; {fix}")
    return failed


def unstarted(primary, repo, branch):
    """Why sync keeps repo's feature branch as fresh: its tip at its start commit, no start commit
    held, or no branch of origin tracked in a repo with an origin; None for none."""
    start = worktree.branch_config(primary, branch, worktree.START_KEY)
    if start is None:
        return f"{branch} of {repo} holds no start commit (branch.{branch}.{worktree.START_KEY})"
    if worktree.has_ref(primary, f"refs/heads/{branch}") and git("rev-parse", f"refs/heads/{branch}",
                                                                   cwd=primary) == start:
        return f"{branch} of {repo} sits at its start commit: a fresh feature stays"
    if worktree.has_origin(primary) and worktree.branch_config(primary, branch, "remote") is None:
        return f"{branch} of {repo} tracks no branch of origin: a fresh feature stays; run `git push -u origin " \
               f"{branch}`, or run `epc worktree remove {branch}`"
    return None


def no_one_branch(folder):
    """Why the branch folder folder resolves to no feature branch."""
    return f"no one branch of its worktrees takes the folder {folder}"


def feature_folders(ws, listed):
    """{branch folder: (its feature branch, None) or (None, why it stays)} of each branch folder
    holding a feature worktree; a worktree at no branch folder, under another repo's name, stays
    out. listed: repo -> the Listed of each of its worktrees."""
    branches, others = {}, {}
    for place in layout.checkouts(ws):
        if place.kind != "feature" or place.folder is None or place.task is not None or place.repo not in listed:
            continue
        entry = next((item for item in listed[place.repo] if item.path == str(place.root.resolve())), None)
        if entry and entry.branch:
            branch = entry.branch
            try:
                held = layout.branch_folder(branch)
            except layout.LayoutError:
                held = None
            if held != place.folder:
                others.setdefault(place.folder, []).append(f"{place.root} holds {branch}, of another folder")
                continue
        else:
            branch = worktree.folder_branch(layout.path(ws, place.repo), place.folder)
        branches.setdefault(place.folder, set()).add(branch)
    out = {}
    for folder in sorted(set(branches) | set(others)):
        found = branches.get(folder, set())
        if folder in others:
            out[folder] = (None, "; ".join(others[folder]))
        elif len(found) != 1 or None in found:
            out[folder] = (None, no_one_branch(folder))
        else:
            out[folder] = (next(iter(found)), None)
    return out


def task_names(ws, folder, branch, listed):
    """The task of each task folder of the feature branch, on disk or listed by git: its task id, or
    for a folder outside the form its name."""
    names = {task.name for task in layout.subfolders(ws.root / layout.TASKS / folder)}
    names |= {path.parent.name for path in worktree.open_tasks(ws, branch, listed)}
    return sorted(worktree.folder_task(name) or name for name in names)


def folder_removals(ws, branch, listed):
    """(the Removal of each task folder's worktrees, of the feature folder's) of the merged feature
    branch; refuses with every reason a worktree stays, a branch at its start commit or without one
    among them."""
    refusals, tasks, features = [], [], []
    for task in task_names(ws, layout.branch_folder(branch), branch, listed):
        for repo in listed:
            try:
                found = worktree.removal(ws, repo, branch, task, listed[repo])
            except Failure as error:
                refusals.append(str(error))
                continue
            if found:
                tasks.append(found)
    for repo in listed:
        try:
            found = worktree.removal(ws, repo, branch, None, listed[repo], fetch=False, remote_base=True)
        except Failure as error:
            refusals.append(str(error))
            continue
        if found is None:
            continue
        features.append(found)
        if found.branch is not None:
            reason = unstarted(layout.path(ws, repo), repo, branch)
            if reason:
                refusals.append(reason)
    if refusals:
        raise Failure("; ".join(refusals))
    return tasks, features


def remove_folder(ws, branch, listed):
    """Removes the merged feature folder of branch, its task folders first; returns the failures. A
    refused folder stays, reported."""
    folder = ws.root / layout.branch_folder(branch)
    try:
        tasks, features = folder_removals(ws, branch, listed)
    except Failure as error:
        print(f"epc: kept {folder}: {error}")
        return [], False
    failed = worktree.remove_all(ws, tasks, "epc sync")
    for removal in tasks:
        worktree.remove_empty(removal.target.parent, ws.root)
    if failed:
        return failed + [f"kept {folder}: a task worktree of {branch} stays"], False
    failed = worktree.remove_all(ws, features, "epc sync")
    worktree.remove_empty(folder, ws.root)
    return failed, True


def move_peers(ws, folder):
    """Moves each clean peer of the feature folder folder to origin's default branch; returns the
    failures. A peer holding changes stays, reported."""
    failed = []
    for place in layout.checkouts(ws):
        if place.kind != "peer" or place.task is not None or place.folder != folder:
            continue
        primary = layout.path(ws, place.repo)
        if not worktree.has_origin(primary):
            continue
        try:
            worktree.check_peer(place.root)
        except Failure as error:
            print(f"epc: kept the peer {place.root} where it is: {error}")
            continue
        try:
            default, ref = worktree.default_base(primary, place.repo)
            if git("rev-parse", "HEAD", cwd=place.root) != git("rev-parse", ref, cwd=primary):
                git("switch", "-q", "--detach", ref, cwd=place.root)
                print(f"epc: moved the peer {place.root} to origin/{default}")
        except Failure as error:
            failed.append(str(error))
    return failed


def clone_missing(ws):
    """Clones each repo ws lists whose primary checkout is missing, with its shims and setup;
    returns the failures."""
    failed = []
    for repo, entry in ws.repos.items():
        primary = layout.path(ws, repo)
        if (primary / ".git").exists():
            continue
        if primary.exists() or primary.is_symlink():
            failed.append(f"{primary} exists and holds no checkout of {repo}; move it aside, then run `epc sync` again")
            continue
        primary.parent.mkdir(parents=True, exist_ok=True)
        try:
            workspace.checked_clone(config.origin(entry), primary, repo, ws.root, {})
        except Failure as error:
            failed.append(str(error))
            continue
        print(f"epc: cloned {config.origin(entry)} into {primary}")
        try:
            if (primary / layout.CONFIG).is_file():
                hooks.write_shims(primary)
            workspace.setup(ws, repo, primary)
        except (Failure, config.ConfigError) as error:
            failed.append(str(error))
    return failed


def write_harness(ws):
    """Rewrites the harness of ws; returns the failures. A workspace without its pinned kit tree
    keeps its harness, reported."""
    try:
        harness.kit_tree(ws)
    except harness.Failure as error:
        print(f"epc: kept the harness: {error}")
        return []
    try:
        harness.write(ws)
    except config.ConfigError as error:
        return [f"the harness: {error}"]
    return []


def block_failures(ws, primaries):
    """Each marked block of the primary checkouts, {repo: its primary}, that differs from the kit's,
    as check.verification compares them, with its fix."""
    from . import check
    failed = []
    for repo, primary in primaries.items():
        own = launcher.is_own_kit(primary)
        kit = primary if own else lambda: check.pinned_blocks(ws, launcher.read_pin(primary)[0])
        fix = "copy the block's text from blocks/ between its markers" if own \
            else f"run `epc install` in a task worktree of {repo}"
        try:
            problems = check.verification(primary, kit)
        except config.ConfigError as error:
            failed.append(f"the marked blocks of {primary} went unread: {error}")
            continue
        failed += [f"{primary}/{problem}: {fix}" for problem in problems]
    return failed


def match_remotes(ws, repo, primary):
    """Adds each remote ws lists for repo and its primary checkout lacks, fetching it; reports one
    whose URL differs and one the config omits, changing neither; returns the failures."""
    listed, failed = ws.repos[repo]["remotes"], []
    held = {name: git("remote", "get-url", name, cwd=primary)
            for name in git("remote", cwd=primary).splitlines()}
    for name, url in listed.items():
        if name not in held:
            git("remote", "add", name, url, cwd=primary)
            print(f"epc: added the remote {name} {url} to {primary}")
            try:
                git("fetch", "-q", name, cwd=primary)
            except Failure as error:
                failed.append(str(error))
        elif held[name] != url:
            print(f"epc: the remote {name} of {primary} names {held[name]}, and the workspace's {layout.CONFIG} "
                  f"{url}; kept both: set the one you mean")
    for name in held:
        if name not in listed:
            print(f"epc: the remote {name} of {primary} is missing from the workspace's {layout.CONFIG}; kept the remote")
    return failed


def unlisted_checkouts(ws):
    """Reports each checkout in the primary folder the workspace's config omits, keeping it."""
    for folder in layout.subfolders(ws.root / layout.PRIMARY):
        if folder.name not in ws.repos and (folder / ".git").exists():
            print(f"epc: {folder} is a checkout the workspace's {layout.CONFIG} omits; kept the checkout: list it under "
                  "repos, or move it out")


def merged_epics(session, ws, branches):
    """(the epic, (owner/repo, number), of the newest merged PR by a writer of each of branches in
    each of ws's repos session serves (tracking.epic_of); the failures, each naming the refresh)."""
    found, failed = [], []
    for repo in ws.repos:
        host, own = tracking.served(ws, repo)
        if host is not session.host:
            continue
        for branch in branches:
            try:
                pull = next((pull for pull in reversed(session.head_pulls(own, branch))
                             if pull.state == "merged" and session.trusted(pull.repo, pull.author)), None)
                held = pull and tracking.epic_of(session, pull)
            except provider.HostError as error:
                failed.append(f"the epic of {branch} of {own} went unread: {error}; run "
                              "`epc epic refresh <epic>`")
                continue
            if held:
                found.append(held)
    return found, failed


def host_steps(ws, features, merged):
    """For each provider serving a repo of ws: refreshes the epics of the merged feature branches
    merged; names each mismatch of the features, {branch: its task folders}, the PRs, the issues,
    the assignments and the other epics' lists; warns once for a provider without a token. Returns
    the failures."""
    failed = []
    for host in provider.PROVIDERS:
        repos = epic.workspace_repos(ws.root, host)
        if not repos:
            continue
        try:
            session = provider.session_of(host)
        except provider.HostError as error:
            print(f"epc: skipped the host steps of {host.name}: {error}")
            continue
        touched, unread = merged_epics(session, ws, merged)
        failed += unread
        failed += epic.sync_host(session, repos, touched, sys.stdout)
        failed += tracking.check_features(ws, session, repos, features)
        sys.stdout.flush()
        failed += items.check_assignees(session, repos)
    return failed


def sync(cwd=None):
    """Syncs the workspace holding cwd; a failure exits 1 once the rest has run."""
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.CONVERT)
    ws = config.load_workspace(root)
    failed = clone_missing(ws)
    primaries = {repo: layout.path(ws, repo) for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()}
    unlisted_checkouts(ws)
    for repo, primary in primaries.items():
        failed += repair(primary, layout.linked_places(ws, repo))
    sessions = {}
    for repo, primary in primaries.items():
        failed += sync_fork(ws, repo, primary, sessions)
        failed += update_primary(primary)
    failed += write_harness(ws)
    sys.stdout.flush()
    failed += block_failures(ws, primaries)
    listed = {repo: worktree.worktrees(primary) for repo, primary in primaries.items()}
    folders = feature_folders(ws, listed)
    features = {branch: task_names(ws, folder, branch, listed) for folder, (branch, _) in folders.items()
                if branch is not None}
    # Folders fill_peers leaves: those kept as they are, and those whose removal ran, a failed one included.
    left, merged = set(), []
    for folder, (branch, why) in folders.items():
        removed = False
        if branch is None:
            print(f"epc: kept {ws.root / folder}: {why}")
            left.add(folder)
        else:
            found, removed = remove_folder(ws, branch, listed)
            failed += found
            if found or removed:
                left.add(folder)
            if removed:
                merged.append(branch)
                features.pop(branch)
                listed = {repo: worktree.worktrees(primary) for repo, primary in primaries.items()}
        if not removed:
            failed += move_peers(ws, folder)
        sys.stdout.flush()
    failed += host_steps(ws, features, merged)
    sys.stdout.flush()
    unused, unread = unused_versions(ws)
    if unread:
        failed.append(f"kept every version folder: {'; '.join(unread)}")
        unused = []
    for folder in unused:
        try:
            shutil.rmtree(folder)
        except OSError as error:
            failed.append(f"cannot delete the version folder {folder}: {error}")
            continue
        print(f"epc: deleted {folder}, a version folder no checkout and not the workspace pins")
    sys.stdout.flush()
    # After the removals: a primary lacking its origin lands on its local branch this run.
    for repo, primary in primaries.items():
        try:
            failed += match_remotes(ws, repo, primary)
            workspace.set_gh_default(primary)
        except Failure as error:
            failed.append(str(error))
    failed += worktree.fill_peers(ws, list(primaries), left)
    sys.stdout.flush()
    for repo, primary in primaries.items():
        try:
            workspace.run_checkout(ws, repo, primary, "prune")
        except (Failure, config.ConfigError) as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0
