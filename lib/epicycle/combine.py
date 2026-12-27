"""epc repo combine: another clone's work joins a repo; no code here writes in the clone."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
from pathlib import Path
from typing import NamedTuple

from . import config
from . import layout
from . import tracking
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


# The names git gives the entries of a bare repo's folder.
GIT_ENTRY = re.compile(
    r"[A-Z_]*HEAD|config|description|hooks|info|objects|refs|packed-refs|branches|remotes|logs"
    r"|worktrees|modules|lfs|index|shallow|gc\.pid|gc\.log|rr-cache"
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
        raise Failure(
            f"{path} holds no git clone; run `epc repo combine <folder of a clone>`, or for a fork "
            "or an upstream without one, `epc repo add --fork <upstream URL>`"
        )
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
    return str((clone.top / url).resolve()) if workspace.is_relative_path(url) else url


def choose(ws: layout.Workspace, clone: Clone, name: str | None, cwd: Path, rerun: str) -> str:
    """The repo the clone combines into: name, else the one listing the clone's origin URL
    as its origin, else as another remote, else the one of cwd or the only one.
    Of several repos listing the URL, cwd's counts, else the run refuses."""
    url = read_git("remote", "get-url", "origin", cwd=clone.common)
    if name is None and url is not None:
        key = workspace.url_key(url, clone.top)
        for every in (False, True):
            found = [
                repo
                for repo, entry in ws.repos.items()
                if key
                in (
                    workspace.url_key(held, clone.top)
                    for held in (entry["remotes"].values() if every else [config.origin(entry)])
                )
            ]
            if found:
                here = layout.place(ws, cwd).repo
                if len(found) > 1 and here not in found:
                    raise Failure(
                        f"the repos {' and '.join(found)} list {url}; run `{rerun} --repo <name>`"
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
            f"{folder} holds uncommitted files ({worktree.some(dirty)}); commit them on a new branch there"
        )
    noted = (
        [f"{folder} holds ignored files, which go with it: {worktree.some(ignored)}"]
        if ignored
        else []
    )
    for path in dict.fromkeys(worktree.checked_out_submodules(folder)):
        inner_left, inner_noted = checkout_work(folder / path, [], submodule=True)
        left, noted = left + inner_left, noted + inner_noted
    return left, noted


def beside(folder: Path, trees: list[Path]) -> list[Path]:
    """The entries of folder, and of its folders that hold a worktree of trees,
    that are no worktree of trees."""
    out = []
    for entry in sorted(folder.iterdir()):
        if entry in trees:
            continue
        if any(entry in tree.parents for tree in trees):
            out += beside(entry, trees)
        else:
            out.append(entry)
    return out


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
    if clone.top == clone.common:
        others = [
            str(entry.relative_to(clone.top))
            for entry in beside(clone.top, linked)
            if not (entry.parent == clone.top and GIT_ENTRY.fullmatch(entry.name))
        ]
        if others:
            left.append(
                f"{clone.top} holds what is neither git's nor a worktree of it ({worktree.some(others)}); "
                "move each out of it"
            )
    # (commit, what holds it there, what brings it back)
    loose = []
    for index, found in enumerate(records):
        if index == 0 and clone.top == clone.common:
            continue
        folder = linked[index - 1] if index else clone.top
        if found.branch is None and found.head and found.head.strip("0"):
            loose.append((found.head, f"{folder} holds a commit on no branch", ""))
        if index and not (folder.is_dir() and common_dir(folder) == clone.common):
            unlock = (
                f", {worktree.unlock_step(clone.top, folder)}; then" if found.locked else " and"
            )
            left.append(
                f"{clone.top} records a worktree at {folder}, which is not its worktree now; if the "
                f"clone or the worktree moved, run `git -C {top} worktree repair "
                f"<where the worktree is>`; else move what is there aside{unlock} run "
                f"`git -C {top} worktree prune`"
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


def borrows(clone: Clone, primary: Path) -> bool:
    """Whether the repo of primary reads objects that the clone stores, itself or through
    a repo it borrows from."""
    return any(
        Path(line.removeprefix("alternate: ")).resolve().is_relative_to(clone.common)
        for line in git("count-objects", "-v", cwd=primary).splitlines()
        if line.startswith("alternate: ")
    )


def list_url(ws: layout.Workspace, repo: str, clone: Clone, name: str, rerun: str) -> bool:
    """Lists the clone's origin URL as the remote name of repo; False where it is listed so."""
    url = read_git("remote", "get-url", "origin", cwd=clone.common)
    if url is None:
        raise Failure(f"{clone.top} has no origin for --remote to list; run `{rerun}`")
    url = absolute(url, clone)
    entry, primary = ws.repos[repo], layout.path(ws, repo)
    key = workspace.url_key(url, clone.top)
    if key == str(primary.resolve()):
        raise Failure(f"{url} is the checkout of {repo} itself, no remote of it; run `{rerun}`")
    listed = [
        other
        for other, held in entry["remotes"].items()
        if workspace.url_key(held, clone.top) == key
    ]
    if name in listed:
        return False
    if listed:
        raise Failure(f"{repo} lists {url} as {listed[0]}; run `{rerun}`")
    old = config.origin(entry)
    new = {name: url}
    if name == "origin":
        new = {config.UPSTREAM: old, **new}
    # A name the change takes is free, or holds the URL it gets; a disk folding case
    # holds one of two names that differ in case.
    held = {
        other.lower(): (other, git("remote", "get-url", other, cwd=primary))
        for other in git("remote", cwd=primary).splitlines()
    }
    held.update({other.lower(): (other, to) for other, to in entry["remotes"].items()})
    for taken, to in new.items():
        found, there = held.get(taken.lower(), (taken, to))
        if taken != "origin" and (
            found != taken
            or workspace.url_key(to, clone.top) != workspace.url_key(there, clone.top)
        ):
            raise Failure(f"{repo} holds {found} as {there}; run `{rerun} --remote <another name>`")
    workspace.set_remote(ws, repo, new, f"{rerun} --remote {shlex.quote(name)}")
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


def remote_lines(ws: layout.Workspace, repo: str, clone: Clone, rerun: str) -> list[str]:
    """A line per remote of the clone whose URL the repo does not list."""
    listed = ws.repos[repo]["remotes"]
    held = [*listed.values(), str(layout.path(ws, repo))]
    known = {workspace.url_key(url, clone.top) for url in held}
    out = []
    for name in git("remote", cwd=clone.common).splitlines():
        url = git("remote", "get-url", name, cwd=clone.common)
        if workspace.url_key(url, clone.top) in known:
            continue
        url = absolute(url, clone)
        if os.path.isabs(url) and not os.path.exists(url):
            continue
        if name == "origin":
            out.append(
                f"{clone.top} has the origin {url}, which {repo} does not list; to list it, run "
                f"`{rerun} --remote <name>`, with "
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


def take_branch(
    ws: layout.Workspace, primary: Path, name: str, commit: str, default_ref: str
) -> bool:
    """Creates the branch name at commit, tracking origin's of its name where origin has one,
    with its start commit, its merge base with default_ref;
    False where git or the layout refuses the name.
    The config comes first, as in worktree.create: a rerun takes a branch that is absent."""
    values = {config.START_KEY: workspace.start_commit(primary, commit, default_ref)}
    if has_ref(primary, f"refs/remotes/origin/{name}"):
        values |= {"remote": "origin", "merge": f"refs/heads/{name}"}
    try:
        worktree.check_folder(ws, name)
        for key, value in values.items():
            git("config", f"branch.{name}.{key}", value, cwd=primary)
        git("branch", "--no-track", "--", name, commit, cwd=primary)
    except Failure:
        with contextlib.suppress(Failure):
            git("config", "--remove-section", f"branch.{name}", cwd=primary)
        return False
    return True


def combine(
    path: str, name: str | None = None, listed_as: str | None = None, cwd: str | Path | None = None
) -> int:
    """Makes the clone holding path a remote of a repo, gives the repo each branch and tag
    it lacks and names what stays only in the clone.
    listed_as: the remote name the clone's origin URL takes in the repo."""
    cwd = Path(cwd or Path.cwd())
    given = cwd / path
    if layout.find_workspace(cwd) is None:
        again = ["epc", "repo", "combine", str(given.resolve())]
        again += ["--repo", name] if name else []
        again += ["--remote", listed_as] if listed_as else []
        raise Failure(f"runs inside a workspace; run `{shlex.join(again)}` there")
    ws = worktree.load(cwd)
    clone = find_clone(given)
    refuse_listed(ws, clone, given)
    if git("rev-parse", "--is-shallow-repository", cwd=clone.common) == "true":
        raise Failure(
            f"{clone.top} is a shallow clone; run "
            f"`git -C {shlex.quote(str(clone.top))} fetch --unshallow`"
        )
    rerun = f"epc repo combine {shlex.quote(str(clone.top))}"
    repo = choose(ws, clone, name, cwd, rerun)
    primary = layout.path(ws, repo)
    flag = f" --repo {repo}" if len(ws.repos) > 1 else ""
    roots = git("rev-list", "--max-parents=0", "--all", cwd=primary).split()
    if not any(has_commit(clone.common, root) for root in roots):
        url = read_git("remote", "get-url", "origin", cwd=clone.common)
        add = shlex.quote(absolute(url, clone)) if url else "<url>"
        raise Failure(
            f"{clone.top} shares no commit with {repo}; run `{rerun} --repo <name>` "
            f"for the repo it is a clone of, or `epc repo add {add}`"
        )
    rerun += flag
    if listed_as and list_url(ws, repo, clone, listed_as, rerun):
        ws = config.load_workspace(ws.root)
    listed = []
    for remote in git("remote", cwd=primary).splitlines():
        if remote not in ws.repos[repo]["remotes"]:
            continue
        try:
            workspace.fetch_remote(primary, remote)
        except Failure:
            if remote in ("origin", config.UPSTREAM):
                raise
            print(f"epc: passed over the remote {remote} of {repo}, whose fetch failed")
            continue
        listed.append(remote)
    try:
        default, default_ref = default_base(primary, repo)
    except Failure:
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
        elif ref.lower() not in branches and take_branch(ws, primary, short, oid, default_ref):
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
    if borrows(clone, primary):
        alternates = primary / ".git" / "objects" / "info" / "alternates"
        left.append(
            f"{repo} borrows its objects from {clone.top}; run "
            f"`git -C {shlex.quote(str(primary))} repack -a -d`, then "
            f"`rm {shlex.quote(str(alternates))}`"
        )
    titled = tracking.UNTITLED if tracking.served(ws, repo)[0] else None
    for short in taken:
        print(
            f"epc: added the branch {short} to {repo}; "
            f"run `{tracking.add_command(ws, repo, short, titled=titled)}`"
        )
    if covered:
        print(
            f"epc: left out {covered} branches that origin of {repo} holds; "
            f"for one, run `epc feature take <branch>{flag}`"
        )
    if diverged:
        print(f"epc: {diverged}")
    for line in remote_lines(ws, repo, clone, rerun) + noted + left:
        print(f"epc: {line}")
    if left:
        print(f"epc: {clone.top} alone holds the work above; once it is done, run `{rerun}` again")
        return 0
    if not clone.common.is_relative_to(clone.top):
        folders.append(clone.common)
    lfs = ""
    if lacks_lfs(clone, primary):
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
