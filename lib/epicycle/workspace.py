"""Builds a workspace around its primary checkouts: its config and pin, its version folder, each
repo's shims and setup, and the agent harness (lib/epicycle/harness.py). `epc clone` builds one
from a remote; `epc convert` builds one around checkouts in place; `epc install` and `epc update`
at the workspace move its pin and refresh its harness.
"""

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import config, harness, hooks, launcher, layout

CONFIG = layout.CONFIG


class Failure(Exception):
    """A refusal with its reason; the command exits 1."""


def git(*args, cwd):
    """git's stdout; a failing git raises Failure with its stderr."""
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=config.project_env())
    if run.returncode != 0:
        raise Failure(f"git {' '.join(args)}: {run.stderr.strip()}")
    return run.stdout.strip()


def repo_name(url):
    """The folder git clone names for url: its last path component, trailing slashes and .git
    dropped."""
    name = re.sub(r"/+\.git/*$", "", url.rstrip("/"))
    name = re.split(r"[/:]", name)[-1]
    name = name[:-len(".git")] if name.endswith(".git") else name
    if not config.names_repo_folder(name):
        raise Failure(f"{url} takes the repo name {name!r}, which names no repo folder")
    return name


def same_origin(url, origin, cwd):
    """url, as given in cwd, names origin, as git stores it: the same text, or the same local path."""
    if url == origin:
        return True
    local = Path(cwd) / url
    return local.exists() and local.resolve() == Path(origin).resolve()


def pin(primaries, releases=None):
    """(version, commit) a new workspace pins: main for a primary that is the kit's own checkout;
    else the newest release a primary checkout pins, else the newest release."""
    if any(launcher.is_own_kit(Path(primary)) for primary in primaries):
        return layout.MAIN, None
    releases = releases or launcher.Releases()
    pins = [launcher.read_pin(primary) for primary in primaries]
    pins = [(version, commit) for version, commit in pins if launcher.RELEASE.fullmatch(version or "")]
    if not pins:
        return releases.newest()
    version, commit = max(pins, key=lambda found: launcher.release_key(found[0]))
    return version, commit or releases.resolve(version)


def write_config(root, repos, version, commit):
    """Writes the workspace's epicycle.json at root: repos, name -> its origin, and the pin. A
    config in place is kept; returns whether it wrote one."""
    path = Path(root) / CONFIG
    if path.exists():
        return False
    data = {"repos": {name: {"origin": origin} for name, origin in repos.items()}, "version": version}
    if commit:
        data["commit"] = commit
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def setup(workspace, repo, root):
    """Runs the checkout.setup of the checkout of repo at root, from root."""
    commands = config.checkout_commands(workspace, repo, root)
    command = commands.checkout.get("setup") if commands else None
    if not command:
        return
    run = subprocess.run(command, shell=True, cwd=root, env=config.project_env())
    if run.returncode != 0:
        raise Failure(f"checkout.setup exited {run.returncode} in {root}: {command}")


def lay_out(root, releases=None):
    """Completes the workspace at root around its primary checkouts: places the version folder
    its config pins, writes the shims of each primary holding its own epicycle.json, runs each
    primary's setup and writes the harness. Returns the workspace."""
    workspace = config.load_workspace(Path(root).resolve())
    if workspace.version and workspace.version != layout.MAIN:
        launcher.workspace_release(workspace, workspace.version, workspace.commit, releases)
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if (primary / CONFIG).is_file():
            hooks.write_shims(primary)
        setup(workspace, repo, primary)
    harness.write(workspace)
    return workspace


def finish(root, releases):
    """Lays the workspace at root out and prints its pin."""
    workspace = lay_out(root, releases)
    pinned = f"{workspace.version} ({launcher.short(workspace.commit)})" if workspace.commit else workspace.version
    print(f"epc: the workspace {root} runs {pinned}")
    return 0


def clone(url, path=None, cwd=None, releases=None):
    """Builds a one-repo workspace at path (default: the repo's name, in cwd) from url: the
    primary checkout at <path>/main, the config, the version folder, the shims and setup. A
    workspace already holding the repo keeps its checkout and config."""
    cwd = Path(cwd or Path.cwd())
    if layout.find_workspace(cwd):
        raise Failure(f"runs outside a workspace; add the repo to this one: epc repo add {url}")
    name = repo_name(url)
    root = (cwd / (path or name)).resolve()
    held = layout.find_workspace(root)
    if held and held != root:
        raise Failure(f"{root} sits in the workspace {held}; add the repo to it: epc repo add {url}")
    if held:
        workspace = config.load_workspace(root)
        if name not in workspace.repos:
            raise Failure(f"{root} is a workspace without {name}; add the repo to it: epc repo add {url}")
        origin = workspace.repos[name]["origin"]
        if not same_origin(url, origin, cwd):
            raise Failure(f"{root} holds {name} from {origin}, and {url} is another origin")
        primary = layout.path(workspace, name)
    else:
        primary = root / layout.PRIMARY
    if (primary / ".git").exists():
        origin = git("remote", "get-url", "origin", cwd=primary)
        if not same_origin(url, origin, cwd):
            raise Failure(f"{primary} holds a clone of {origin}, and {url} is another origin")
    else:
        if root.exists() and not held and (not root.is_dir() or any(root.iterdir())):
            raise Failure(f"{root} exists and is no empty folder")
        made = not root.exists()
        root.mkdir(parents=True, exist_ok=True)
        try:
            git("clone", "-q", "--", url, str(primary), cwd=cwd)
        except Failure:
            if made:
                root.rmdir()
            raise
        print(f"epc: cloned {url} into {primary}")
    if not held:
        origin = git("remote", "get-url", "origin", cwd=primary)
        if write_config(root, {name: origin}, *pin([primary], releases)):
            print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)


def install(root, version=None, update=False, releases=None):
    """Pins the workspace at root and writes its harness: at version where given; else update
    moves to the newest release and install keeps the pin, else takes the newest release. Places
    the version folder; each repo keeps its own pin."""
    root = Path(root).resolve()
    workspace = config.load_workspace(root)
    before = workspace.version
    if before == layout.MAIN and not version:
        if update:
            raise Failure(f"{Path(root) / CONFIG} pins {layout.MAIN}, which runs the kit's primary checkout; "
                          "it moves with that checkout")
        harness.write(workspace)
        return 0
    releases = releases or launcher.Releases()
    if version:
        commit = releases.resolve(version)
    elif before and not update:
        version, commit = before, workspace.commit or releases.resolve(before)
    else:
        version, commit = releases.newest()
    launcher.workspace_release(workspace, version, commit, releases)
    path = Path(root) / CONFIG
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if (data.get("version"), data.get("commit")) != (version, commit):
        path.write_text(config.pinned_text(text, data, version, commit), encoding="utf-8")
        print(f"epc: the workspace moved from {before or 'no pin'} to {version} ({launcher.short(commit)}); "
              "each repo keeps its own pin")
    else:
        print(f"epc: the workspace runs {version} ({launcher.short(commit)})")
    harness.write(config.load_workspace(root))
    return 0


# --- convert -----------------------------------------------------------------------------------


class Move:
    """A primary checkout the conversion places.

    name    the repo's name in the workspace config
    source  where the checkout sits
    target  where the workspace holds it; source where it sits in place
    """

    def __init__(self, name, source, target):
        self.name, self.source, self.target = name, source, target

    @property
    def moves(self):
        return self.source != self.target


def checkout_of(directory):
    """The root of the git working tree holding directory; None outside one."""
    run = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=directory, capture_output=True, text=True,
                         env=config.project_env())
    return Path(run.stdout.strip()).resolve() if run.returncode == 0 and run.stdout.strip() else None


def is_primary(folder):
    return (folder / ".git").is_dir()


def origin_of(checkout):
    try:
        return git("remote", "get-url", "origin", cwd=checkout)
    except Failure:
        raise Failure(f"{checkout} has no origin; add it: git -C {checkout} remote add origin <url>") from None


def no_primary(top):
    """The refusal of the checkout at top whose .git is a file: a linked worktree names its primary."""
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=top))
    gitdir = Path(git("rev-parse", "--path-format=absolute", "--git-dir", cwd=top))
    if common.name == ".git" and gitdir.parent == common / "worktrees" and is_primary(common.parent):
        return f"{top} is a linked worktree; convert its primary checkout: epc convert {common.parent}"
    return f"{top} is no primary checkout: its .git is a file; convert a checkout whose .git is a folder"


def held_checkouts(folder):
    """The primary checkouts folder holds: each subfolder that is one, and each in its main."""
    main = folder / layout.PRIMARY
    found = [f for f in layout.subfolders(folder, dot=False) if is_primary(f)]
    return found + ([] if is_primary(main) else [f for f in layout.subfolders(main, dot=False) if is_primary(f)])


def plan(target):
    """(the workspace root, a Move per primary checkout) converting the checkout holding target, or
    the folder of checkouts target."""
    top = checkout_of(target)
    if top:
        if not is_primary(top):
            raise Failure(no_primary(top))
        held = held_checkouts(target) if target != top else []
        if held:
            raise Failure(f"{target} sits in the checkout {top} and holds checkouts of its own: "
                          f"{', '.join(f.name for f in held)}; convert the checkout: epc convert {top}; convert "
                          f"the folder of checkouts: GIT_CEILING_DIRECTORIES={target.parent} epc convert {target}")
        name = repo_name(origin_of(top))
        if top.name == layout.PRIMARY and not (top.parent / ".git").exists():
            return top.parent, [Move(name, top, top)]
        return top, [Move(name, top, top / layout.PRIMARY)]
    main = target / layout.PRIMARY
    if is_primary(main):
        others = [f.name for f in layout.subfolders(target, dot=False) if f != main and is_primary(f)]
        if others:
            raise Failure(f"{target} holds the checkout {layout.PRIMARY} beside {', '.join(others)}; a workspace of "
                          f"several repos holds each at {layout.PRIMARY}/<repo>")
        return target, [Move(repo_name(origin_of(main)), main, main)]
    held = held_checkouts(target)
    found = [f for f in held if f.parent == target]
    placed = [f for f in held if f.parent == main]
    if not found and not placed:
        raise Failure(f"{target} is no git checkout and holds none")
    names = [f.name for f in found + placed]
    shared = sorted({name for name in names if names.count(name) > 1})
    if shared:
        raise Failure(f"{target} holds {', '.join(shared)} both beside and inside {layout.PRIMARY}")
    if len(names) == 1:
        if placed:
            raise Failure(f"{placed[0]} is the one checkout; a workspace of one repo holds it at {main}")
        return target, [Move(repo_name(origin_of(found[0])), found[0], main)]
    return target, [Move(f.name, f, main / f.name) for f in found + placed]


def linked_worktrees(checkout):
    """(path, lock reason or None) of each linked worktree of the repo of the primary at checkout."""
    out, entry = [], None
    for line in git("worktree", "list", "--porcelain", cwd=checkout).splitlines() + [""]:
        if line.startswith("worktree "):
            entry = [Path(line[len("worktree "):]), None]
        elif entry and line == "locked":
            entry[1] = ""
        elif entry and line.startswith("locked "):
            entry[1] = line[len("locked "):]
        elif not line and entry:
            out.append(tuple(entry))
            entry = None
    return [(path, lock) for path, lock in out if path.resolve() != checkout.resolve()]


def refusals(move):
    """Each reason the checkout of move stays as it is."""
    source, out = move.source, []
    states = {"rebase-merge": "a rebase", "rebase-apply": "a rebase", "MERGE_HEAD": "a merge"}
    for name in sorted({state for path, state in states.items() if (source / ".git" / path).exists()}):
        out.append(f"{source} is in the middle of {name}; finish or abort it, then convert")
    for path, lock in linked_worktrees(source):
        if lock is not None and lock != layout.PEER_LOCK:
            out.append(f"the worktree {path} is locked{f' ({lock})' if lock else ''}; unlock it: "
                       f"git worktree unlock {path}")
    taken = move.target.exists() or move.target.is_symlink()
    if move.moves and taken and move.target.parent != move.source:
        out.append(f"{move.target} exists")
    if (source / CONFIG).is_file():
        try:
            config.load(source)
            own = hooks.own_hook(source)
        except config.ConfigError as error:
            return out + [str(error)]
        if own:
            out.append(f"{own} is a hook of the repo's own; move it aside, then convert")
    return out


def holders(folder):
    """(pid, command) of each other process whose working directory sits in folder, as lsof reports
    it; none where lsof is missing."""
    try:
        run = subprocess.run(["lsof", "-w", "-b", "-d", "cwd", "-F", "pcn"], cwd="/", capture_output=True,
                             text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out, pid, command = [], None, None
    for line in run.stdout.splitlines():
        if line.startswith("p"):
            pid, command = line[1:], None
        elif line.startswith("c"):
            command = line[1:]
        elif line.startswith("n") and pid != str(os.getpid()):
            path = Path(line[1:])
            if path == folder or folder in path.parents:
                out.append((pid, command))
    return out


def aside(source):
    """The sibling name a checkout takes while a new folder takes its path."""
    return source.parent / f".{source.name}.epicycle-convert"


def move_checkouts(moves):
    """Moves each checkout to its target: one at the root itself through a temporary sibling name,
    the rest by a rename each. Any failure or interrupt moves back the ones moved; a Failure names
    each checkout that stays moved."""
    placed, made = [], []  # [move, where its checkout sits]; folders made
    try:
        for move in moves:
            if not move.moves:
                continue
            if move.target.parent == move.source:
                mode = move.source.stat().st_mode & 0o7777
                parked = aside(move.source)
                os.rename(move.source, parked)
                placed.append([move, parked])
                move.source.mkdir()
                made.append(move.source)
                move.source.chmod(mode)
                os.rename(parked, move.target)
                placed[-1][1] = move.target
            else:
                if not move.target.parent.exists():
                    move.target.parent.mkdir()
                    made.append(move.target.parent)
                os.rename(move.source, move.target)
                placed.append([move, move.target])
    except BaseException as error:
        stuck = []
        for move, where in reversed(placed):
            try:
                if where == move.target and move.target.parent == move.source:
                    os.rename(where, aside(move.source))
                    where = aside(move.source)
                if move.source in made:
                    move.source.rmdir()
                    made.remove(move.source)
                os.rename(where, move.source)
            except OSError:
                stuck.append(f"{move.source} sits at {where}")
        for folder in reversed(made):
            with contextlib.suppress(OSError):
                folder.rmdir()
        if stuck:
            raise Failure(f"cannot move the checkouts ({str(error) or type(error).__name__}), and these stay moved: "
                          + "; ".join(stuck)) from error
        if isinstance(error, OSError):
            raise Failure(f"cannot move the checkouts, and moved none: {error}") from error
        raise


def repair(primary, worktrees):
    """Runs git worktree repair in primary for the linked worktrees, (path before, path after) the
    moves, warning of what it leaves broken; prints each worktree."""
    present = [after for _, after in worktrees if after.exists()]
    run = subprocess.run(["git", "worktree", "repair", *map(str, present)], cwd=primary, capture_output=True,
                         text=True, env=config.project_env())
    for line in (run.stderr.strip().splitlines() if run.returncode != 0 else []):
        print(f"epc: warning: git worktree repair: {line}", file=sys.stderr)
    for before, after in worktrees:
        if not after.exists():
            print(f"epc: the linked worktree {before} is missing")
        elif before != after:
            print(f"epc: the linked worktree {before} moved with the checkout to {after}")
        else:
            print(f"epc: the linked worktree {after} stays where it is")


def moved_path(path, moves):
    """path after the moves: a path inside a moved checkout moves with it."""
    for move in moves:
        if move.moves and (path == move.source or move.source in path.parents):
            return move.target / path.relative_to(move.source)
    return path


def convert(path=None, cwd=None, releases=None):
    """Turns the checkout holding path (default: cwd), or the folder of checkouts path, into a
    workspace in place: moves each primary checkout to its place, repairs its linked worktrees,
    writes the config and lays the workspace out. A workspace already in place is laid out again."""
    cwd = Path(cwd or Path.cwd())
    target = (cwd / (path or ".")).resolve()
    if not target.is_dir():
        raise Failure(f"{target} is no folder")
    held = layout.find_workspace(target)
    if held:
        workspace = config.load_workspace(held)
        for repo in workspace.repos:
            primary = layout.path(workspace, repo)
            if is_primary(primary):
                repair(primary, [(found, found) for found, _ in linked_worktrees(primary)])
        return finish(held, releases)
    root, moves = plan(target)
    found = [reason for move in moves for reason in refusals(move)]
    if (root / CONFIG).is_file() and all(move.source != root for move in moves) \
            and layout.workspace_repos(root) is None:
        found.append(f"{root / CONFIG} holds no repos; move it aside, then convert")
    for move in moves:
        if move.moves and move.target.parent == move.source:
            parked = aside(move.source)
            if parked.exists() or parked.is_symlink():
                found.append(f"{parked} exists; move it aside, then convert")
    if found:
        raise Failure("; ".join(found))
    origins = {move.name: origin_of(move.source) for move in moves}
    version, commit = pin([move.source for move in moves], releases)
    if commit:
        releases = releases or launcher.Releases()
        if releases.cached(commit) is None:
            releases.store(f"{commit}.tar.gz", releases.download(commit))
    worktrees = {move.name: [path for path, _ in linked_worktrees(move.source)] for move in moves}
    moving = [move for move in moves if move.moves]
    for move in moving:
        for pid, command in holders(move.source):
            print(f"epc: warning: process {pid} ({command}) works in {move.source}; it follows the checkout to "
                  f"{move.target}", file=sys.stderr)
    move_checkouts(moves)
    for move in moving:
        print(f"epc: moved {move.source} to {move.target}")
    if moving:
        print("epc: update by hand the absolute paths naming the old checkout paths in scripts and aliases, "
              "and editor settings naming the old repo root")
        print(f"epc: open sessions at {root}; they keep their path, and with it their memory")
    for move in moves:
        repair(move.target, [(path, moved_path(path, moves)) for path in worktrees[move.name]])
    link = root / launcher.VERSIONS
    if link.is_symlink():
        link.unlink()
        print(f"epc: removed the link {link}")
    if write_config(root, origins, version, commit):
        print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)
