"""Builds a workspace around its primary checkouts: its config and pin, its version folder, each
repo's shims and setup, and the agent harness (lib/epicycle/harness.py). `epc clone` builds one
from a remote; `epc convert` builds one around checkouts in place; `epc repo add` adds a repo;
`epc install` and `epc update` at the workspace move its pin and refresh its harness.
"""

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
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
        raise Failure(f"{url} takes the repo name {name!r}, which names no repo folder: {config.REPO_NAME_RULE}")
    return name


def other_name(url, name):
    """The name a repo from url takes beside a held repo name: <owner>-<name>, the owner the URL's
    segment before the repo's; <name> where the URL names none."""
    parts = re.split(r"[/:]", url.rstrip("/"))
    owner = parts[-2] if len(parts) > 1 else ""
    return f"{owner}-{name}" if owner and config.names_repo_folder(f"{owner}-{name}") else "<name>"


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
    """Writes the workspace's epicycle.json at root: repos, name -> its remotes, remote name -> URL,
    and the pin. A config in place is kept; returns whether it wrote one."""
    path = Path(root) / CONFIG
    if path.exists():
        return False
    data = {"repos": {name: {"remotes": remotes} for name, remotes in repos.items()}, "version": version}
    if commit:
        data["commit"] = commit
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def run_checkout(workspace, repo, root, key):
    """Runs checkout.<key> of the checkout of repo at root, from root; a non-zero exit raises Failure."""
    commands = config.checkout_commands(workspace, repo, root)
    command = commands.checkout.get(key) if commands else None
    if not command:
        return
    run = subprocess.run(command, shell=True, cwd=root, env=config.project_env())
    if run.returncode != 0:
        raise Failure(f"checkout.{key} exited {run.returncode} in {root}: {command}")


def setup(workspace, repo, root):
    """Runs the checkout.setup of the checkout of repo at root, from root."""
    run_checkout(workspace, repo, root, "setup")


def teardown(workspace, repo, root):
    """Runs the checkout.teardown of the checkout of repo at root, from root; a folder gone skips it."""
    if Path(root).is_dir():
        run_checkout(workspace, repo, root, "teardown")


def lay_out(root, releases=None):
    """Completes the workspace at root around its primary checkouts: places the version folder
    its config pins, writes the shims of each present primary holding its own epicycle.json, runs
    each present primary's setup and writes the harness. Returns the workspace."""
    workspace = config.load_workspace(Path(root).resolve())
    if workspace.version and workspace.version != layout.MAIN:
        launcher.workspace_release(workspace, workspace.version, workspace.commit, releases)
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if not (primary / ".git").exists():
            continue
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
    """Builds a workspace at path (default: the repo's name, in cwd) from url: the primary checkout
    at <path>/main/<name>, the config, the version folder, the shims and setup. A workspace
    already holding the repo keeps its checkout and config."""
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
        listed_repo(workspace, name, url, cwd, root)
        return finish(root, releases)
    primary = root / layout.PRIMARY / name
    if (primary / ".git").exists():
        origin = git("remote", "get-url", "origin", cwd=primary)
        if not same_origin(url, origin, cwd):
            raise Failure(f"{primary} holds a clone of {origin}, and {url} is another origin")
    else:
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            raise Failure(f"{root} exists and is no empty folder")
        made = not root.exists()
        root.mkdir(parents=True, exist_ok=True)
        try:
            git("clone", "-q", "--", url, str(primary), cwd=cwd)
        except Failure:
            shutil.rmtree(root if made else root / layout.PRIMARY, ignore_errors=True)
            raise
        print(f"epc: cloned {url} into {primary}")
    origin = git("remote", "get-url", "origin", cwd=primary)
    if write_config(root, {name: {"origin": origin}}, *pin([primary], releases)):
        print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)


def listed_repo(workspace, name, url, cwd, holder, hint=""):
    """Keeps the primary checkout of the repo name, which the workspace lists, cloning url into its
    place where it is missing; refuses url as another origin, naming the workspace as holder and
    the way out as hint."""
    origin = config.origin(workspace.repos[name])
    if not same_origin(url, origin, cwd):
        raise Failure(f"{holder} holds {name} from {origin}, and {url} is another origin{hint}")
    primary = layout.path(workspace, name)
    if (primary / ".git").exists():
        held = git("remote", "get-url", "origin", cwd=primary)
        if not same_origin(url, held, cwd):
            raise Failure(f"{primary} holds a clone of {held}, and {url} is another origin")
        return
    if primary.exists() or primary.is_symlink():
        raise Failure(f"{primary} exists and holds no checkout")
    primary.parent.mkdir(parents=True, exist_ok=True)
    clone_into(url, primary, cwd)
    print(f"epc: cloned {url} into {primary}")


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
        return write_harness(root)
    releases = releases or launcher.Releases()
    if version:
        commit = releases.resolve(version)
    elif before and not update:
        version, commit = before, workspace.commit or releases.resolve(before)
    else:
        version, commit = releases.newest()
    tree = launcher.workspace_release(workspace, version, commit, releases)
    path = Path(root) / CONFIG
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if (data.get("version"), data.get("commit")) != (version, commit):
        path.write_text(config.pinned_text(text, data, version, commit), encoding="utf-8")
        print(f"epc: the workspace moved from {before or 'no pin'} to {version} ({launcher.short(commit)}); "
              "each repo keeps its own pin")
    else:
        print(f"epc: the workspace runs {version} ({launcher.short(commit)})")
    if launcher.same_kit(tree, harness.KIT):
        return write_harness(root)
    # Each version writes the harness by its own rules.
    command = tree / launcher.COMMAND
    env = dict(config.project_env(), **{launcher.INSTALLER: "1"})
    sys.stdout.flush()
    return subprocess.run([str(command), "install"], cwd=root, env=env).returncode


def write_harness(root):
    """Writes the harness of the workspace at root, as it pins."""
    harness.write(config.load_workspace(Path(root).resolve()))
    return 0


# --- convert -----------------------------------------------------------------------------------


class Move:
    """A primary checkout the conversion places.

    name    the repo's name in the workspace config
    source  where the checkout sits
    target  where the workspace holds it, <root>/main/<name>; source where it sits in place
    """

    def __init__(self, name, source, target):
        self.name, self.source, self.target = name, source, target

    @property
    def moves(self):
        return self.source != self.target


def is_primary(folder):
    return (folder / ".git").is_dir()


def origin_of(checkout):
    try:
        return git("remote", "get-url", "origin", cwd=checkout)
    except Failure:
        raise Failure(f"{checkout} has no origin; add it: git -C {checkout} remote add origin <url>") from None


def remotes_of(checkout):
    """Remote name -> URL of each remote of the checkout; its origin required."""
    remotes = {"origin": origin_of(checkout)}
    for remote in git("remote", cwd=checkout).splitlines():
        remotes.setdefault(remote, git("remote", "get-url", remote, cwd=checkout))
    return remotes


def is_relative_path(url):
    """Whether git reads the remote URL url as a path relative to the top of the working tree."""
    colon, slash = url.find(":"), url.find("/")
    return "://" not in url and not (colon != -1 and (slash == -1 or colon < slash)) and not os.path.isabs(url)


def relative_remotes(checkout, remotes):
    """(name, URL, the path it names) of each remote of the checkout at checkout whose URL is a
    relative path."""
    return [(name, url, (checkout / url).resolve()) for name, url in remotes.items() if is_relative_path(url)]


BARE = "is a bare repo, which holds no working tree to convert; clone it into a checkout, then convert that"


def is_bare(gitdir):
    """Whether core.bare is true in the repo of gitdir, read through git, so a config.worktree under
    extensions.worktreeConfig counts; False where gitdir holds no repo."""
    run = subprocess.run(["git", f"--git-dir={gitdir}", "config", "--type=bool", "--get", "core.bare"],
                         capture_output=True, text=True, env=config.project_env())
    return run.returncode == 0 and run.stdout.strip() == "true"


def bare_refusal(checkout):
    """The refusal of the checkout at checkout whose repo is bare; None for any other checkout."""
    gitdir = layout.gitdir_of(checkout)
    common = layout.common_dir(gitdir) if gitdir else None
    if common is None or not is_bare(common):
        return None
    if common == checkout / ".git":
        return f"{common} {BARE}"
    return f"the repo of {checkout}, {common}, {BARE}"


def bare_refusals(folder):
    """The refusal of each bare repo folder and its main hold: a bare clone, or a checkout whose
    .git is or names one."""
    main = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    held += [] if is_primary(main) else layout.subfolders(main, dot=False)
    out = []
    for sub in held:
        reason = f"{sub} {BARE}" if is_bare(sub) else bare_refusal(sub) if (sub / ".git").exists() else None
        out += [reason] if reason else []
    return out


def no_primary(top):
    """The refusal of the checkout at top whose .git is a file: a linked worktree names its primary,
    or the move into the workspace its primary sits in."""
    gitdir = layout.gitdir_of(top)
    common = layout.common_dir(gitdir) if gitdir else None
    if common and common.name == ".git" and gitdir.parent == common / "worktrees" and is_primary(common.parent):
        move = layout.worktree_move(top, launcher.checked_out_branch(top))
        if move:
            return f"{top} is a linked worktree of a workspace's primary checkout; move it into the workspace: {move}"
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
    top = layout.checkout_root(target)
    if top:
        bare = bare_refusal(top)
        if bare:
            raise Failure(bare)
        if not is_primary(top):
            raise Failure(no_primary(top))
        held = held_checkouts(target) if target != top else []
        if held:
            raise Failure(f"{target} sits in the checkout {top} and holds checkouts of its own: "
                          f"{', '.join(f.name for f in held)}; convert the checkout: epc convert {top}; convert "
                          f"the folder of checkouts: GIT_CEILING_DIRECTORIES={target.parent} epc convert {target}")
        name = repo_name(origin_of(top))
        return top, [Move(name, top, top / layout.PRIMARY / name)]
    if is_bare(target):
        raise Failure(f"{target} {BARE}")
    main = target / layout.PRIMARY
    bare = bare_refusals(target)
    if bare:
        raise Failure("; ".join(bare))
    held = held_checkouts(target)
    if not held:
        raise Failure(f"{target} is no git checkout and holds none")
    # main itself a checkout moves into itself first, emptying the folder the others move into.
    moves = sorted((Move(f.name, f, main / f.name) for f in held), key=lambda move: move.source != main)
    shared = [[move for move in moves if move.target == place] for place in dict.fromkeys(m.target for m in moves)]
    shared = [f"{' and '.join(str(move.source) for move in group)} each go to {group[0].target}"
              for group in shared if len(group) > 1]
    if shared:
        raise Failure("; ".join(shared) + "; rename one, then convert")
    return target, moves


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


def in_progress(git_dir):
    """The operations a checkout whose git dir is git_dir is in the middle of: a rebase, a merge."""
    states = {"rebase-merge": "a rebase", "rebase-apply": "a rebase", "MERGE_HEAD": "a merge"}
    return sorted({state for path, state in states.items() if (git_dir / path).exists()})


def stranded_submodules(worktrees, moved, then):
    """A refusal per linked worktree among worktrees holding checked-out submodules whose way to
    its git dir the moves change: each submodule's .git file and core.worktree name the other
    relative to the depth they sit at. moved maps a path to where it sits after the moves."""
    out = []
    for path in worktrees:
        path = path.resolve()
        gitdir = layout.gitdir_of(path)
        if gitdir is None or not (gitdir / "modules").is_dir():
            continue
        if not git("submodule", "foreach", "--quiet", "--recursive", "pwd", cwd=path):
            continue
        if os.path.relpath(gitdir, path) != os.path.relpath(moved(gitdir), moved(path)):
            out.append(f"the worktree {path} holds submodules, which lose their git dirs in the move; "
                       f"deinit them: git -C {path} submodule deinit --all, then {then}")
    return out


def move_refusals(moves, worktrees, then):
    """Each reason the checkouts of moves stay where they are: one mid-rebase or mid-merge, a
    locked worktree among worktrees, (path, lock reason or None) each, one holding submodules the
    moves strand, a sibling name a move takes; then names the command to run again."""
    out = []
    for move in moves:
        gitdir = layout.gitdir_of(move.source)
        out += [f"{move.source} is in the middle of {name}; finish or abort it, then {then}"
                for name in (in_progress(gitdir) if gitdir else [])]
    for path, lock in worktrees:
        if lock is not None and lock != layout.PEER_LOCK:
            out.append(f"the worktree {path} is locked{f' ({lock})' if lock else ''}; unlock it: "
                       f"git worktree unlock {path}")
    out += stranded_submodules([path for path, _ in worktrees], lambda path: moved_path(path, moves), then)
    for move in moves:
        parked = aside(move.source)
        if move.moves and move.source in move.target.parents and (parked.exists() or parked.is_symlink()):
            out.append(f"{parked} exists; move it aside, then {then}")
    return out


def placement_refusals(move, moves):
    """Each reason the primary checkout of move takes no place in a new workspace: its target taken,
    outside the source of each of moves, which empties as it moves, its own epicycle.json or a hook
    of its own refused."""
    out = []
    taken = move.target.exists() or move.target.is_symlink()
    freed = any(other.moves and other.source in move.target.parents for other in moves)
    if move.moves and taken and not freed:
        out.append(f"{move.target} exists")
    if (move.source / CONFIG).is_file():
        try:
            config.load(move.source)
            own = hooks.own_hook(move.source)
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
    return source.parent / f".{source.name}.epicycle-move"


def move_checkouts(moves):
    """Moves each checkout to its target: one into a folder of its own through a temporary sibling
    name, the rest by a rename each. Any failure or interrupt moves back the ones moved; a Failure
    names each checkout that stays moved."""
    placed, made = [], []  # [move, where its checkout sits]; folders made
    try:
        for move in moves:
            if not move.moves:
                continue
            if move.source in move.target.parents:
                mode = move.source.stat().st_mode & 0o7777
                parked = aside(move.source)
                os.rename(move.source, parked)
                placed.append([move, parked])
                folder = move.source
                for part in ("", *move.target.relative_to(move.source).parts[:-1]):
                    folder = folder / part
                    folder.mkdir()
                    made.append(folder)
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
                if where == move.target and move.source in move.target.parents:
                    os.rename(where, aside(move.source))
                    where = aside(move.source)
                for folder in [f for f in reversed(made) if f == move.source or move.source in f.parents]:
                    folder.rmdir()
                    made.remove(folder)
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


# What the workspace root leaves unloaded of a repo's own agent setup, which stays in its checkout.
REPO_ONLY = (".claude/settings.json, .claude/settings.local.json, .claude/commands, .claude/rules, "
             ".mcp.json and CLAUDE.md text beyond @AGENTS.md")


def outside_worktrees(root, worktrees):
    """Names the move into the workspace at root of each linked worktree outside it."""
    for path in worktrees:
        move = layout.worktree_move(path, launcher.checked_out_branch(path)) if path.exists() else None
        if move:
            print(f"epc: the linked worktree {path} sits outside the workspace, where its hooks refuse to run; "
                  f"move it in: {move}")


def stage_version(root, version, commit, releases):
    """A temporary folder beside root holding the version folder of the pin (version, commit), which
    proves the pin runs before anything moves; None for the pin main."""
    if version == layout.MAIN:
        return None
    stage = None
    try:
        stage = Path(tempfile.mkdtemp(dir=root.parent, prefix=f".{root.name}.epicycle-"))
        launcher.version_folder(stage / version, version, commit, releases)
    except BaseException as error:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if isinstance(error, OSError):
            raise Failure(f"cannot place the version folder of {version} beside {root}, and moved nothing: "
                          f"{error}") from error
        raise
    return stage


def convert(path=None, cwd=None, releases=None):
    """Turns the checkout holding path (default: cwd), or the folder of checkouts path, into a
    workspace in place: places the pinned version folder, moves each primary checkout to its place,
    repairs its linked worktrees, writes the config and lays the workspace out. A workspace already
    in place is laid out again. Names the move into the workspace of each linked worktree outside
    it."""
    cwd = Path(cwd or Path.cwd())
    target = (cwd / (path or ".")).resolve()
    if not target.is_dir():
        raise Failure(f"{target} is no folder")
    held = layout.find_workspace(target)
    if held:
        workspace = config.load_workspace(held)
        worktrees = []
        for repo in workspace.repos:
            primary = layout.path(workspace, repo)
            if is_primary(primary):
                found = [found for found, _ in linked_worktrees(primary)]
                repair(primary, [(path, path) for path in found])
                worktrees += found
        finish(held, releases)
        outside_worktrees(held, worktrees)
        return 0
    root, moves = plan(target)
    worktrees = {move.name: linked_worktrees(move.source) for move in moves}
    found = move_refusals(moves, [found for listed in worktrees.values() for found in listed], "convert")
    found += [reason for move in moves for reason in placement_refusals(move, moves)]
    if (root / CONFIG).is_file() and all(move.source != root for move in moves) \
            and layout.workspace_repos(root) is None:
        found.append(f"{root / CONFIG} holds no repos; move it aside, then convert")
    remotes = {move.name: remotes_of(move.source) for move in moves}
    found += config.workspace_problems({"repos": {name: {"remotes": held} for name, held in remotes.items()}})
    if found:
        raise Failure("; ".join(found))
    relative = {move.name: relative_remotes(move.source, remotes[move.name]) for move in moves if move.moves}
    version, commit = pin([move.source for move in moves], releases)
    stage = stage_version(root, version, commit, releases)
    try:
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
            for move in moving:
                for name, url, named in relative[move.name]:
                    print(f"epc: the remote {name} of {move.name} names {url}, relative to {move.source}; "
                          f"point it at {named}: git -C {shlex.quote(str(move.target))} remote set-url {name} "
                          f"{shlex.quote(str(named))}")
            print(f"epc: a session at {root} loads the workspace's harness; each repo's own {REPO_ONLY} stay in "
                  "its checkout under main and load in a session opened there alone: move what the workspace "
                  "needs to its root")
            print(f"epc: open sessions at {root}; they keep their path, and with it their memory")
        for move in moves:
            repair(move.target, [(path, moved_path(path, moves)) for path, _ in worktrees[move.name]])
        if stage is not None:
            placed = root / layout.VERSIONS / version
            if not placed.exists():
                placed.parent.mkdir(exist_ok=True)
                os.rename(stage / version, placed)
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
    if write_config(root, remotes, version, commit):
        print(f"epc: wrote {root / CONFIG}")
    finish(root, releases)
    outside_worktrees(root, [moved_path(path, moves) for listed in worktrees.values() for path, _ in listed])
    return 0


# --- repo add ----------------------------------------------------------------------------------


def clone_into(url, path, cwd):
    """Clones url, as given in cwd, into path; git leaves nothing at path where it fails."""
    git("clone", "-q", "--", url, str(path), cwd=cwd)
    return git("remote", "get-url", "origin", cwd=path)


def add_to_config(root, name, origin):
    """Lists the repo name, cloned from origin, in the repos of the workspace's epicycle.json at root."""
    path = Path(root) / CONFIG
    data = json.loads(path.read_text(encoding="utf-8"))
    data["repos"][name] = {"remotes": {"origin": origin}}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def checked_clone(url, path, name, cwd, workspace):
    """Clones url into path as the repo name and returns its origin; a clone whose own
    epicycle.json or hooks the shims refuse, or whose origin another repo of workspace holds, is
    removed, naming the repo."""
    origin = clone_into(url, path, cwd)
    try:
        shared = next((held for held, entry in workspace.repos.items() if config.origin(entry) == origin), None)
        if shared:
            raise config.ConfigError(f"the workspace holds its origin {origin} as {shared}")
        if (path / CONFIG).is_file():
            config.load(path)
            own = hooks.own_hook(path)
            if own:
                raise config.ConfigError(f"{own} is a hook of the repo's own")
    except config.ConfigError as error:
        shutil.rmtree(path)
        raise Failure(f"the repo {name} from {url} cannot join the workspace: {error}") from None
    except BaseException:
        shutil.rmtree(path)
        raise
    return origin


def repo_add(url, name=None, cwd=None, releases=None):
    """Adds the repo at url to the workspace holding cwd as name (default: the repo's name, as git
    clone names it): clones it into main/<name>, lists it in the config, lays the workspace out and
    gives each feature and task folder made with the default peers a peer of it. A repo the
    workspace already lists keeps its checkout."""
    cwd = Path(cwd or Path.cwd())
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(f"runs inside a workspace; build one from the repo: epc clone {url}")
    if name is None:
        name = repo_name(url)
    elif not config.names_repo_folder(name):
        raise Failure(f"{name!r} names no repo folder: {config.REPO_NAME_RULE}")
    workspace = config.load_workspace(root)
    rename = f"; name the new repo: epc repo add {url} {other_name(url, name)}"
    if name in workspace.repos:
        listed_repo(workspace, name, url, cwd, "the workspace", rename)
        return finish(root, releases)
    twin = next((held for held in workspace.repos if held.lower() == name.lower()), None)
    if twin:
        raise Failure(f"the workspace holds {twin}, one name with {name} ignoring case{rename}")
    shared = next((held for held, entry in workspace.repos.items() if same_origin(url, config.origin(entry), cwd)),
                  None)
    if shared:
        raise Failure(f"the workspace holds {url} as {shared}")
    target = root / layout.PRIMARY / name
    if target.exists() or target.is_symlink():
        raise Failure(f"{target} exists")
    add_to_config(root, name, checked_clone(url, target, name, cwd, workspace))
    print(f"epc: cloned {url} into {target}")
    print(f"epc: added {name} to {root / CONFIG}")
    finish(root, releases)
    from . import worktree  # worktree imports this module
    return worktree.add_peers(root, name)
