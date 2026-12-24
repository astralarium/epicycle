"""epc repo combine: another clone's work joins a repo; no code here writes in the clone."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import NamedTuple

from . import config
from . import convert
from . import layout
from . import workspace
from . import worktree
from .git import Failure
from .git import default_base
from .git import git
from .git import has_commit
from .git import has_ref
from .git import is_ancestor
from .git import is_bare
from .git import read_git

# The prefix of the remote a clone becomes in the repo.
PREFIX = "clone-"
# Reads a checkout without writing its index or starting its file monitor.
# The branch header keeps git()'s strip off the first entry.
STATUS = (
    *("--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain", "--branch"),
    *("-z", "--no-renames", "--untracked-files=normal", "--ignored", "--ignore-submodules=dirty"),
)


class Clone(NamedTuple):
    """The clone combine reads: its common git dir, and its main worktree or bare repo."""

    common: Path
    top: Path


def common_dir(folder: Path) -> Path | None:
    """The common git dir of the repo holding folder; None outside one."""
    found = read_git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=folder)
    return Path(found).resolve() if found else None


def find_clone(path: Path) -> Clone:
    common = common_dir(path) if path.is_dir() else None
    if common is None:
        raise Failure(f"{path} holds no git clone; run `epc repo combine <folder of a clone>`")
    if is_bare(common):
        return Clone(common, common)
    # A submodule's git dir names its checkout.
    named = read_git("--git-dir=.", "config", "--get", "core.worktree", cwd=common)
    if named:
        return Clone(common, (common / named).resolve())
    if common.name == ".git":
        return Clone(common, common.parent)
    gitdir = read_git("rev-parse", "--absolute-git-dir", cwd=path)
    top = read_git("rev-parse", "--show-toplevel", cwd=path)
    if top and gitdir and Path(gitdir).resolve() == common:
        return Clone(common, Path(top))
    raise Failure(f"{common} records no main checkout; run `epc repo combine <its main checkout>`")


def leaving(ws: layout.Workspace, repo: str, into: str) -> str:
    """The steps that make the repo of ws a clone to combine, into the --repo option into."""
    return (
        f"run `mv {shlex.quote(str(layout.path(ws, repo)))} <new folder>`, then "
        f"`git -C <new folder> worktree repair`, delete repos.{repo} from "
        f"{ws.root / layout.CONFIG}, then run `epc repo combine <new folder>{into}`, "
        "then `epc sync`"
    )


def refuse_listed(ws: layout.Workspace, clone: Clone, given: Path) -> None:
    """Refuses a clone that is a repo of ws, with the steps that make it none,
    or that is a remote a repo of ws lists."""
    another = "run `epc repo combine <another clone>`"
    for repo, entry in ws.repos.items():
        primary = layout.path(ws, repo)
        if not (primary / ".git").exists():
            continue
        if common_dir(primary) == clone.common:
            if len(ws.repos) == 1:
                raise Failure(f"{given} is the workspace's repo {repo} itself; {another}")
            into = " --repo <name>" if len(ws.repos) > 2 else ""
            raise Failure(
                f"{given} is the repo {repo} of the workspace; to combine it into another, "
                f"{leaving(ws, repo, into)}"
            )
        for remote, url in entry["remotes"].items():
            folder = primary / url.removeprefix("file://")
            if folder.is_dir() and common_dir(folder) == clone.common:
                raise Failure(f"{given} is the {remote} remote of {repo} itself; {another}")


def absolute(url: str, clone: Clone) -> str:
    """url of a remote of the clone, as it reads from any folder."""
    return str((clone.top / url).resolve()) if convert.is_relative_path(url) else url


def choose(ws: layout.Workspace, clone: Clone, name: str | None, cwd: Path) -> str:
    """The repo the clone combines into: name, else the one listing the clone's origin URL
    as its origin, else as another remote, else the one of cwd or the only one.
    Of several repos listing the URL, cwd's counts, else the run refuses."""
    url = read_git("remote", "get-url", "origin", cwd=clone.common)
    if name is None and url is not None:
        for every in (False, True):
            found = [
                repo
                for repo, entry in ws.repos.items()
                if any(
                    workspace.same_repo(url, held, clone.top)
                    for held in (entry["remotes"].values() if every else [config.origin(entry)])
                )
            ]
            if found:
                here = layout.place(ws, cwd).repo
                if len(found) > 1 and here not in found:
                    raise Failure(
                        f"the repos {' and '.join(found)} list {url}; run "
                        f"`epc repo combine {shlex.quote(str(clone.top))} --repo <name>`"
                    )
                name = here if here in found else found[0]
                break
    return worktree.chosen_repos(ws, [name] if name else [], cwd)[0]


def remote_name(primary: Path, clone: Clone) -> str:
    """The remote of the clone in the repo: the one holding its URL, else a free one,
    named after the folder of the clone."""
    folder = clone.top.parent if clone.top.name == ".git" else clone.top
    stem = PREFIX + re.sub(r"[\W_]+", "-", folder.name.lower())
    held = {
        name: read_git("config", "--get", f"remote.{name}.url", cwd=primary)
        for name in git("remote", cwd=primary).splitlines()
    }
    own = [name for name, url in held.items() if url == str(clone.top) and name.startswith(PREFIX)]
    if own:
        return own[0]
    name, number = stem, 1
    while name in held:
        number += 1
        name = f"{stem}-{number}"
    return name


def add_remote(primary: Path, clone: Clone) -> str:
    """Makes the clone a remote of the repo, fetched: its branches under <remote>/,
    its tags under <remote>.tags/."""
    name = remote_name(primary, clone)
    heads = f"+refs/heads/*:refs/remotes/{name}/*"
    tags = f"+refs/tags/*:refs/remotes/{name}.tags/*"
    if name not in git("remote", cwd=primary).splitlines():
        git("remote", "add", "--no-tags", name, str(clone.top), cwd=primary)
    git("config", "--replace-all", f"remote.{name}.fetch", heads, cwd=primary)
    git("config", "--add", f"remote.{name}.fetch", tags, cwd=primary)
    # Else a plain fetch of it under fetch.pruneTags deletes the repo's own tags.
    git("config", f"remote.{name}.pruneTags", "false", cwd=primary)
    workspace.fetch(primary, name, heads, tags)
    return name


def refs_of(cwd: Path, *patterns: str) -> dict[str, str]:
    """refname -> object of each ref of the patterns."""
    out = git("for-each-ref", "--format=%(objectname) %(refname)", *patterns, cwd=cwd)
    return {ref: oid for oid, ref in (line.split(" ", 1) for line in out.splitlines())}


def holds(cwd: Path, commit: str, *refs: str) -> bool:
    """Whether the rev-list arguments refs reach commit."""
    return read_git("rev-list", "-n1", commit, "--not", *refs, cwd=cwd) == ""


def some(names: list[str]) -> str:
    more = len(names) - 8
    return ", ".join(names[:8]) + (f" and {more} more" if more > 0 else "")


def status(folder: Path, inside: list[Path]) -> tuple[list[str], list[str]]:
    """(the uncommitted and untracked paths, the ignored ones) of the checkout folder,
    the worktrees at inside aside."""
    aside = [
        f":(exclude,literal){path.relative_to(folder)}" for path in inside if folder in path.parents
    ]
    fields = git(*STATUS, "--", ".", *aside, cwd=folder).split("\0")
    entries = [(field[:2], field[3:]) for field in fields[1:] if field]
    return (
        [path for kind, path in entries if kind != "!!"],
        [path for kind, path in entries if kind == "!!"],
    )


def stashes(folder: Path) -> list[tuple[str, str]]:
    """(commit, subject) of each stash of the repo of folder, stash@{0} first."""
    if not has_ref(folder, "refs/stash"):
        return []
    out = git("log", "-g", "--no-show-signature", "--format=%H %s", "refs/stash", cwd=folder)
    return [(commit, subject) for commit, subject in (s.split(" ", 1) for s in out.splitlines())]


def unpushed_lines(folder: Path) -> list[str]:
    """The line of the branches, stashes and HEAD of the submodule at folder
    with a commit that no remote-tracking branch and no tag of it holds."""
    tips = ["HEAD", *refs_of(folder, "refs/heads")]
    tips += [f"stash@{{{index}}}" for index in range(len(stashes(folder)))]
    local = [tip for tip in tips if not holds(folder, tip, "--remotes", "--tags")]
    if not local:
        return []
    return [
        f"{folder} holds commits that no remote of it holds ({', '.join(local)}); push each with "
        f"`git -C {shlex.quote(str(folder))} push <remote> <one of them>:refs/heads/<new name>`"
    ]


def checkout_work(
    folder: Path, inside: list[Path], submodule: bool = False
) -> tuple[list[str], list[str]]:
    """(the lines of work only in the checkout folder, the lines of its ignored files),
    those of its checked-out submodules included."""
    dirty, ignored = status(folder, inside)
    left = unpushed_lines(folder) if submodule else []
    if dirty:
        left.append(
            f"{folder} holds uncommitted files ({some(dirty)}); commit them on a branch there"
        )
    noted = [f"{folder} holds ignored files, which go with it: {some(ignored)}"] if ignored else []
    for path in dict.fromkeys(worktree.checked_out_submodules(folder)):
        inner_left, inner_noted = checkout_work(folder / path, [], submodule=True)
        left, noted = left + inner_left, noted + inner_noted
    return left, noted


def clone_work(
    clone: Clone, repo: str, primary: Path, held: list[str]
) -> tuple[list[str], list[str], list[Path]]:
    """(the lines of work no fetch brings, the lines of ignored files, the clone's folders).
    held: the rev-list arguments of the repo's own refs."""
    left, noted, folders = [], [], [clone.top]
    top = shlex.quote(str(clone.top))
    records = worktree.worktrees(clone.common)
    # git lists the main worktree first, a submodule's as its git dir.
    linked = [Path(found.path) for found in records[1:]]
    # (commit, what holds it there, what brings it back)
    loose = []
    for index, found in enumerate(records):
        if index == 0 and clone.top == clone.common:
            continue
        folder = linked[index - 1] if index else clone.top
        if found.branch is None and found.head and found.head.strip("0"):
            loose.append((found.head, f"{folder} holds a commit on no branch", ""))
        if index and not (folder.is_dir() and common_dir(folder) == clone.common):
            at = shlex.quote(str(folder))
            unlock = f"`git -C {top} worktree unlock {at}` and " if found.locked else ""
            left.append(
                f"{clone.top} records a worktree at {folder}, which is not its worktree now; if the "
                f"clone or the worktree moved, run `git -C {top} worktree repair "
                "<where the worktree is>`; else move what is there aside and run "
                f"{unlock}`git -C {top} worktree prune`"
            )
            continue
        if index:
            folders.append(folder)
        work, ignored = checkout_work(folder, linked)
        left, noted = left + work, noted + ignored
    for index, (commit, subject) in enumerate(stashes(clone.common)):
        said = f"{clone.top} holds stash@{{{index}}} ({subject})"
        apply = f"; `git stash apply <new name>` in {repo} brings it back as edits"
        loose.append((commit, said, apply))
    for commit, said, then in loose:
        if holds(clone.common, commit, "--branches", "--tags"):
            continue
        if has_commit(primary, commit) and holds(primary, commit, *held):
            continue
        left.append(f"{said}; run `git -C {top} branch <new name> {commit}`{then}")
    return left, noted, folders


def lacks_lfs(clone: Clone, primary: Path) -> bool:
    """Whether the clone stores a Git LFS object that the repo of primary does not."""

    def stored(common: Path) -> set[str]:
        return {name for _, _, names in os.walk(common / "lfs" / "objects") for name in names}

    return not stored(clone.common) <= stored(primary / ".git")


def list_url(ws: layout.Workspace, repo: str, clone: Clone, name: str, flag: str) -> bool:
    """Lists the clone's origin URL as the remote name of repo; False where it is listed so."""
    again = f"epc repo combine {shlex.quote(str(clone.top))}{flag}"
    url = read_git("remote", "get-url", "origin", cwd=clone.common)
    if url is None:
        raise Failure(f"{clone.top} has no origin for --remote to list; run `{again}`")
    url = absolute(url, clone)
    entry, primary = ws.repos[repo], layout.path(ws, repo)
    listed = [
        other
        for other, held in entry["remotes"].items()
        if workspace.same_repo(url, held, clone.top)
    ]
    if name in listed:
        return False
    if listed:
        raise Failure(f"{repo} lists {url} as {listed[0]}; run `{again}`")
    old = config.origin(entry)
    new = {name: url}
    if name == "origin":
        new = {config.UPSTREAM: old, **new}
        for other in ws.repos:
            if other != repo and workspace.same_repo(
                url, config.origin(ws.repos[other]), clone.top
            ):
                raise Failure(
                    f"{url} is the origin of {other}; "
                    f"{leaving(ws, other, f' --repo {repo}')}, then run "
                    f"`{again} --remote origin`"
                )
    # A name the change takes is free, or holds the URL it gets; a disk folding case
    # holds one of two names that differ in case.
    held = {
        other.lower(): (other, git("remote", "get-url", other, cwd=primary))
        for other in git("remote", cwd=primary).splitlines()
    }
    held.update({other.lower(): (other, to) for other, to in entry["remotes"].items()})
    for taken, to in new.items():
        found, there = held.get(taken.lower(), (taken, to))
        if taken != "origin" and (found != taken or not workspace.same_repo(to, there, clone.top)):
            raise Failure(f"{repo} holds {found} as {there}; run `{again} --remote <another name>`")
    workspace.set_remote(ws, repo, new, f"{again} --remote {shlex.quote(name)}")
    if name == "origin":
        print(
            f"epc: origin of {repo} is now {url}, where pushes go too, and {old} is upstream; "
            "open issues and PRs stay on the upstream, and epc reads those of origin"
        )
    return True


def diverged_line(repo: str, primary: Path, default: str) -> str | None:
    """The line of default branches, the fork's and its upstream's, that have diverged."""
    theirs = read_git("symbolic-ref", "-q", f"refs/remotes/{config.UPSTREAM}/HEAD", cwd=primary)
    mine = f"refs/remotes/origin/{default}"
    if not theirs or not has_ref(primary, theirs):
        return None
    if is_ancestor(primary, mine, theirs) or is_ancestor(primary, theirs, mine):
        return None
    return (
        f"{default} of origin and {theirs.rpartition(f'{config.UPSTREAM}/')[2]} of upstream of "
        f"{repo} each hold commits of their own; merge upstream's into {default} on origin, "
        "then run `epc sync`"
    )


def remote_lines(ws: layout.Workspace, repo: str, clone: Clone, flag: str) -> list[str]:
    """A line per remote of the clone whose URL the repo does not list."""
    listed = ws.repos[repo]["remotes"]
    out = []
    for name in git("remote", cwd=clone.common).splitlines():
        url = git("remote", "get-url", name, cwd=clone.common)
        if any(workspace.same_repo(url, held, clone.top) for held in listed.values()):
            continue
        url = absolute(url, clone)
        if name == "origin":
            out.append(
                f"{clone.top} has the origin {url}, which {repo} does not list; to list it, run "
                f"`epc repo combine {shlex.quote(str(clone.top))}{flag} --remote <name>`, with "
                f"origin for your fork, or upstream where the origin of {repo} forks it"
            )
            continue
        key = "<name>" if name in listed else name
        out.append(
            f"{clone.top} has the remote {name} {url}, which {repo} does not list; to keep it, "
            f"add it to repos.{repo}.remotes.{key} in {ws.root / layout.CONFIG}, "
            "then run `epc sync`"
        )
    return out


def take_branch(ws: layout.Workspace, primary: Path, name: str, commit: str) -> bool:
    """Creates the branch name at commit, tracking origin's of its name where origin has one;
    False where git or the layout refuses the name."""
    try:
        worktree.check_folder(ws, name)
        git("branch", "--no-track", "--", name, commit, cwd=primary)
    except Failure:
        return False
    if has_ref(primary, f"refs/remotes/origin/{name}"):
        git("config", f"branch.{name}.remote", "origin", cwd=primary)
        git("config", f"branch.{name}.merge", f"refs/heads/{name}", cwd=primary)
    return True


def combine(
    path: str, name: str | None = None, listed_as: str | None = None, cwd: str | Path | None = None
) -> int:
    """Makes the clone holding path a remote of a repo, gives the repo each branch and tag
    it lacks and names what stays only in the clone.
    listed_as: the remote name the clone's origin URL takes in the repo."""
    cwd = Path(cwd or Path.cwd())
    ws = worktree.load(cwd)
    given = cwd / path
    clone = find_clone(given)
    refuse_listed(ws, clone, given)
    if git("rev-parse", "--is-shallow-repository", cwd=clone.common) == "true":
        raise Failure(
            f"{clone.top} is a shallow clone; run "
            f"`git -C {shlex.quote(str(clone.top))} fetch --unshallow`"
        )
    repo = choose(ws, clone, name, cwd)
    primary = layout.path(ws, repo)
    flag = f" --repo {repo}" if len(ws.repos) > 1 else ""
    roots = git("rev-list", "--max-parents=0", "--all", cwd=primary).split()
    if not any(has_commit(clone.common, root) for root in roots):
        url = read_git("remote", "get-url", "origin", cwd=clone.common)
        add = shlex.quote(absolute(url, clone)) if url else "<url>"
        raise Failure(
            f"{clone.top} shares no commit with {repo}; run `epc repo combine "
            f"{shlex.quote(str(clone.top))} --repo <name>` for the repo it is a clone of, "
            f"or `epc repo add {add}`"
        )
    if listed_as and list_url(ws, repo, clone, listed_as, flag):
        ws = config.load_workspace(ws.root)
    listed = [
        remote
        for remote in git("remote", cwd=primary).splitlines()
        if remote in ws.repos[repo]["remotes"]
    ]
    for remote in listed:
        workspace.fetch_remote(primary, remote)
    try:
        default, default_ref = default_base(primary, repo)
    except Failure:
        rerun = f"epc repo combine {shlex.quote(str(clone.top))}{flag}"
        raise Failure(
            f"the origin of {repo} holds no default branch; push one to it, "
            f"then run `{rerun}` again"
        ) from None
    diverged = diverged_line(repo, primary, default) if listed_as else None
    remote = add_remote(primary, clone)
    held = ["--branches", "--tags", *(f"--remotes={found}" for found in listed)]
    fetched = refs_of(primary, f"refs/remotes/{remote}", f"refs/remotes/{remote}.tags")
    mine = refs_of(primary, "refs/heads", "refs/tags")
    # A disk folding case holds one of two branches that differ in case.
    branches = {ref.lower() for ref in mine}
    taken, stays, new_tags, covered, left = [], [], [], 0, []
    for ref, oid in refs_of(clone.common, "refs/heads", "refs/tags").items():
        kind, short = ref.split("/", 2)[1:]
        under = f"{remote}/{short}" if kind == "heads" else f"{remote}.tags/{short}"
        if fetched.get(f"refs/remotes/{under}") != oid:
            left.append(f"{ref} of {clone.top} did not arrive in {repo}; rename it there")
        elif kind == "tags":
            new_tags.append((short, oid))
        elif is_ancestor(primary, oid, default_ref):
            continue
        elif has_ref(primary, f"refs/remotes/origin/{short}") and is_ancestor(
            primary, oid, f"refs/remotes/origin/{short}"
        ):
            covered += 1
        elif ref.lower() not in branches and take_branch(ws, primary, short, oid):
            branches.add(ref.lower())
            taken.append(short)
        else:
            stays.append((short, oid))
    for short, oid in new_tags:
        ref = f"refs/tags/{short}"
        if ref not in mine:
            try:
                git("update-ref", ref, oid, "", cwd=primary)
                continue
            except Failure:
                pass
        if oid not in refs_of(primary, "refs/tags").values():
            source = shlex.quote(f"{remote}.tags/{short}")
            left.append(
                f"{repo} holds no tag at the {short} of {remote}; run "
                f"`git -C {shlex.quote(str(primary))} tag --no-sign <new name> {source}`"
            )
    # Judged once every branch and tag is in: one of them may hold another's commits.
    for short, oid in stays:
        if not holds(primary, oid, *held):
            source = shlex.quote(f"{remote}/{short}")
            left.append(
                f"the branch {short} of {remote} holds commits that {repo} holds nowhere else; "
                "merge it into a branch, or run "
                f"`git -C {shlex.quote(str(primary))} branch --no-track <new name> {source}`"
            )
    work, noted, folders = clone_work(clone, repo, primary, held)
    left += work
    for short in taken:
        print(
            f"epc: added the branch {short} to {repo}; "
            f"run `epc worktree add {shlex.quote(short)}{flag}`"
        )
    if covered:
        print(
            f"epc: left out {covered} branches that origin of {repo} holds; "
            f"for one, run `epc worktree add <branch>{flag} --take`"
        )
    if diverged:
        print(f"epc: {diverged}")
    for line in remote_lines(ws, repo, clone, flag) + noted + left:
        print(f"epc: {line}")
    if left:
        rerun = f"epc repo combine {shlex.quote(str(clone.top))}{flag}"
        print(f"epc: {clone.top} alone holds the work above; once it is done, run `{rerun}` again")
        return 0
    if not clone.common.is_relative_to(clone.top):
        folders.append(clone.common)
    lfs = ""
    if lacks_lfs(clone, primary):
        rerun = f"epc repo combine {shlex.quote(str(clone.top))}{flag}"
        lfs = (
            f"first run `git -C {shlex.quote(str(primary))} lfs fetch --all {remote}`, which "
            f"reports files the clone lacks too, then `{rerun}`, whose last line without this "
            "step confirms the fetch; then "
        )
    print(
        f"epc: {repo} has every branch, tag and commit of {clone.top}, whose config and hooks go "
        f"with it; {lfs}delete {' and '.join(map(str, folders))}, then run "
        f"`git -C {shlex.quote(str(primary))} remote remove {remote}`"
    )
    return 0
