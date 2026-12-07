"""Builds a workspace around its primary checkouts: its config and pin, its version folder, each
repo's shims and setup, and the agent harness (lib/epicycle/harness.py). `epc init` builds an
empty one; `epc clone` builds one from remotes; `epc convert` builds a Plan of renames, refusals
and by-hand updates, then moves checkouts into a workspace under one rollback Journal;
`epc repo add` adds repos; `epc install` and `epc update` at the workspace move its pin and
refresh its harness.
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


def local_pin(primaries):
    """(version, commit or None) the primaries name, read from disk: main for a primary that is the
    kit's own checkout, else the newest release a primary pins; None for none."""
    if any(launcher.is_own_kit(Path(primary)) for primary in primaries):
        return layout.MAIN, None
    pins = [launcher.read_pin(primary) for primary in primaries]
    pins = [(version, commit) for version, commit in pins if launcher.RELEASE.fullmatch(version or "")]
    return max(pins, key=lambda found: launcher.release_key(found[0])) if pins else None


def resolved_pin(found, releases=None):
    """(version, commit) of a local_pin: its commit resolved where missing, the newest release for
    None."""
    if found is not None and (found[0] == layout.MAIN or found[1]):
        return found
    releases = releases or launcher.Releases()
    if found is None:
        return releases.newest()
    return found[0], releases.resolve(found[0])


def pin(primaries, releases=None):
    """(version, commit) a new workspace pins: main for a primary that is the kit's own checkout;
    else the newest release a primary checkout pins, else the newest release."""
    return resolved_pin(local_pin(primaries), releases)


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


class Spec:
    """A [<name>=]<url> or [<name>=]<path> argument.

    name   the repo name before an equals sign; else the URL's last segment, or None for a path
    value  the URL or path
    given  the argument as written
    """

    def __init__(self, given, name, value):
        self.given, self.name, self.value = given, name, value


def spec(given, url=True):
    """The Spec of the argument given: a name before its first =, where that part holds neither / nor
    :; url names the repo after the URL's last segment where no name is given."""
    head, equals, rest = given.partition("=")
    if equals and head and "/" not in head and ":" not in head:
        if not config.names_repo_folder(head):
            raise Failure(f"{head!r} names no repo folder: {config.REPO_NAME_RULE}")
        return Spec(given, head, rest)
    return Spec(given, repo_name(given) if url else None, given)


def twin_specs(specs):
    """The refusal of two arguments taking one name, ignoring case, or one URL; None for none."""
    names, values = {}, {}
    for found in specs:
        held = names.setdefault(found.name.lower(), found)
        if held is not found:
            return f"{held.given} and {found.given} each take the name {found.name}; name one: <name>=<url>"
        held = values.setdefault(found.value, found)
        if held is not found:
            return f"{found.value} is given twice"
    return None


def init(path=None, cwd=None, releases=None):
    """Builds an empty workspace at path (default: cwd): its config with no repos and the newest
    release's pin, its version folder and the harness."""
    cwd = Path(cwd or Path.cwd())
    root = (cwd / (path or ".")).resolve()
    held = layout.find_workspace(root)
    if held:
        raise Failure(f"{root} sits in the workspace {held}; add repos to it: epc repo add <url>")
    top = layout.checkout_root(root)
    if top:
        raise Failure(f"{root} sits in the checkout {top}; init a workspace outside it, or make one of the checkout: "
                      f"epc convert {top}")
    if root.exists() and not root.is_dir():
        raise Failure(f"{root} exists and is no folder")
    if (root / CONFIG).exists():
        raise Failure(f"{root / CONFIG} exists and holds no repos; move it aside, then init")
    root.mkdir(parents=True, exist_ok=True)
    write_config(root, {}, *pin([], releases))
    print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)


def clone(urls, path=None, cwd=None, releases=None):
    """Builds a workspace at path from the [<name>=]<url> arguments urls, as init then repo add: each
    primary checkout at <path>/main/<name>, the config, the version folder, the shims and setup.
    path defaults to the repo's name with one URL. The pin: the newest release a repo pins, else the
    newest release. A workspace already holding each repo keeps its checkouts and config."""
    cwd = Path(cwd or Path.cwd())
    given = " ".join(urls)
    if layout.find_workspace(cwd):
        raise Failure(f"runs outside a workspace; add the repo to this one: epc repo add {given}")
    specs = [spec(url) for url in urls]
    twin = twin_specs(specs)
    if twin:
        raise Failure(twin)
    if path is None and len(specs) > 1:
        raise Failure(f"takes --dir <dir> with several repos: the workspace's folder; epc clone {given} --dir <dir>")
    root = (cwd / (path or specs[0].name)).resolve()
    held = layout.find_workspace(root)
    if held and held != root:
        raise Failure(f"{root} sits in the workspace {held}; add the repo to it: epc repo add {given}")
    if held:
        workspace = config.load_workspace(root)
        unlisted = [found.given for found in specs if found.name not in workspace.repos]
        if unlisted:
            raise Failure(f"{root} is a workspace without {', '.join(s.name for s in specs if s.name not in workspace.repos)}; "
                          f"add the repo to it: epc repo add {' '.join(unlisted)}")
        for found in specs:
            listed_repo(workspace, found.name, found.value, cwd, root)
        return finish(root, releases)
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise Failure(f"{root} exists and is no empty folder")
    made = not root.exists()
    root.mkdir(parents=True, exist_ok=True)
    try:
        origins = clone_all(specs, root, cwd, {})
        pinned = pin([root / layout.PRIMARY / found.name for found in specs], releases)
    except BaseException:
        shutil.rmtree(root if made else root / layout.PRIMARY, ignore_errors=True)
        raise
    write_config(root, {name: {"origin": origin} for name, origin in origins.items()}, *pinned)
    print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)


def listed_repo(workspace, name, url, cwd, holder, hint=""):
    """Keeps the primary checkout of the repo name, which the workspace lists, cloning url into its
    place where it is missing; refuses url as another origin, naming the workspace as holder and
    the way out as hint."""
    check_listed(workspace, name, url, cwd, holder, hint)
    primary = layout.path(workspace, name)
    if not (primary / ".git").exists():
        primary.parent.mkdir(parents=True, exist_ok=True)
        clone_into(url, primary, cwd)
        print(f"epc: cloned {url} into {primary}")


def check_listed(workspace, name, url, cwd, holder, hint=""):
    """Refuses url as another origin than the listed repo name's, or its place holding no checkout."""
    origin = config.origin(workspace.repos[name])
    if not same_origin(url, origin, cwd):
        raise Failure(f"{holder} holds {name} from {origin}, and {url} is another origin{hint}")
    primary = layout.path(workspace, name)
    if (primary / ".git").exists():
        held = git("remote", "get-url", "origin", cwd=primary)
        if not same_origin(url, held, cwd):
            raise Failure(f"{primary} holds a clone of {held}, and {url} is another origin")
    elif primary.exists() or primary.is_symlink():
        raise Failure(f"{primary} exists and holds no checkout")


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
    """A rename of the conversion: a checkout it places.

    name    the repo's name in the workspace config
    source  where the checkout sits
    target  its final path; source where it stays
    """

    def __init__(self, name, source, target):
        self.name, self.source, self.target = name, source, target

    @property
    def moves(self):
        return self.source != self.target


class Refusal:
    """A reason the conversion cannot run, with its fix."""

    def __init__(self, reason, fix=None):
        self.reason, self.fix = reason, fix

    def __str__(self):
        return f"{self.reason}; {self.fix}" if self.fix else self.reason


class Journal:
    """The renames and folders a run made, undone in reverse order."""

    def __init__(self):
        self.steps = []  # (source, target) of a rename; (None, folder) of a folder made

    def rename(self, source, target):
        os.rename(source, target)
        self.steps.append((source, target))

    def mkdir(self, folder):
        folder.mkdir()
        self.steps.append((None, folder))

    def makedirs(self, folder):
        """Makes folder and each missing folder above it."""
        missing = [folder, *folder.parents]
        missing = missing[:next(i for i, f in enumerate(missing) if f.exists())]
        for found in reversed(missing):
            self.mkdir(found)

    def origin(self, path, before):
        """Where the path the rename steps[before] moved first sat."""
        for source, target in reversed(self.steps[:before]):
            if source is not None and target == path:
                path = source
        return path

    def rollback(self):
        """Undoes every step; returns "<path> sits at <where>" of each rename that cannot be undone."""
        stuck, held = [], set()  # held: paths a stuck rename leaves empty
        for at in reversed(range(len(self.steps))):
            source, target = self.steps[at]
            if source is None:
                with contextlib.suppress(OSError):
                    target.rmdir()
                continue
            if target in held:
                held.add(source)
                continue
            try:
                os.rename(target, source)
            except OSError:
                held.add(source)
                stuck.append(f"{self.origin(source, at)} sits at {target}")
        self.steps = []
        return stuck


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


def in_place(target, name=None):
    """(the workspace root, a Move per primary checkout, the Refusals found) converting the checkout
    holding target in place, named name where given, or the folder of checkouts target."""
    top = layout.checkout_root(target)
    if top:
        bare = bare_refusal(top)
        if bare:
            return top, [], [Refusal(bare)]
        if not is_primary(top):
            return top, [], [Refusal(no_primary(top))]
        held = held_checkouts(target) if target != top else []
        if held:
            return top, [], [Refusal(f"{target} sits in the checkout {top} and holds checkouts of its own: "
                                     f"{', '.join(f.name for f in held)}",
                                     f"convert the checkout: epc convert {top}; convert the folder of checkouts: "
                                     f"GIT_CEILING_DIRECTORIES={target.parent} epc convert {target}")]
        try:
            name = name or repo_name(origin_of(top))
        except Failure as error:
            return top, [], [Refusal(str(error))]
        return top, [Move(name, top, top / layout.PRIMARY / name)], []
    if is_bare(target):
        return target, [], [Refusal(f"{target} {BARE}")]
    main = target / layout.PRIMARY
    bare = bare_refusals(target)
    if bare:
        return target, [], [Refusal(reason) for reason in bare]
    held = held_checkouts(target)
    if not held:
        return target, [], [Refusal(f"{target} is no git checkout and holds none", "name a checkout or a folder of "
                                    "checkouts")]
    moves = first_into_main([Move(f.name, f, main / f.name) for f in held], main)
    shared = [[move for move in moves if move.target == place] for place in dict.fromkeys(m.target for m in moves)]
    shared = [f"{' and '.join(str(move.source) for move in group)} each go to {group[0].target}"
              for group in shared if len(group) > 1]
    if shared:
        return target, [], [Refusal("; ".join(shared), "rename one, then convert")]
    return target, moves, []


def first_into_main(moves, main):
    """moves, the move of a checkout at main first: it moves into itself, emptying the folder the
    others move into."""
    return sorted(moves, key=lambda move: move.source != main)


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
    """A Refusal per linked worktree among worktrees holding checked-out submodules whose way to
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
            out.append(Refusal(f"the worktree {path} holds submodules, which lose their git dirs in the move",
                               f"deinit them: git -C {path} submodule deinit --all, then {then}"))
    return out


def move_refusals(moves, worktrees, then):
    """Each Refusal of the checkouts of moves: one mid-rebase or mid-merge, a locked worktree among
    worktrees, (path, lock reason or None) each, one holding submodules the moves strand, a sibling
    name a move takes, a move across filesystems; then names the command to run again."""
    out = []
    for move in moves:
        gitdir = layout.gitdir_of(move.source)
        out += [Refusal(f"{move.source} is in the middle of {name}", f"finish or abort it, then {then}")
                for name in (in_progress(gitdir) if gitdir else [])]
    for path, lock in worktrees:
        if lock is not None and lock != layout.PEER_LOCK:
            out.append(Refusal(f"the worktree {path} is locked{f' ({lock})' if lock else ''}",
                               f"unlock it: git worktree unlock {path}"))
    out += stranded_submodules([path for path, _ in worktrees], lambda path: moved_path(path, moves), then)
    for move in moves:
        parked = aside(move.source)
        if move.moves and move.source in move.target.parents and (parked.exists() or parked.is_symlink()):
            out.append(Refusal(f"{parked} exists", f"move it aside, then {then}"))
        landing = next(folder for folder in move.target.parents if folder.exists())
        if move.moves and move.source.stat().st_dev != landing.stat().st_dev:
            out.append(Refusal(f"{move.source} sits on another filesystem than {move.target}",
                               f"move it to {landing}'s filesystem, or pick a --dir on its own, then {then}"))
    return out


def placement_refusals(move, moves):
    """Each Refusal of the primary checkout of move taking its place: its target taken, outside the
    source of each of moves, which empties as it moves, its own epicycle.json or a hook of its own
    refused."""
    out = []
    taken = move.target.exists() or move.target.is_symlink()
    freed = any(other.moves and other.source in move.target.parents for other in moves)
    if move.moves and taken and not freed:
        out.append(Refusal(f"{move.target} exists"))
    if (move.source / CONFIG).is_file():
        try:
            config.load(move.source)
            own = hooks.own_hook(move.source)
        except config.ConfigError as error:
            return out + [Refusal(str(error))]
        if own:
            out.append(Refusal(f"{own} is a hook of the repo's own", "move it aside, then convert"))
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


def move_checkouts(moves, journal=None):
    """Moves each checkout to its target, journaled in journal: one into a folder of its own through
    a temporary sibling name, the rest by a rename each. Any failure or interrupt undoes the
    journal; a Failure names each checkout that stays moved."""
    journal = journal or Journal()
    try:
        for move in moves:
            if not move.moves:
                continue
            if move.source in move.target.parents:
                mode = move.source.stat().st_mode & 0o7777
                parked = aside(move.source)
                journal.rename(move.source, parked)
                journal.makedirs(move.target.parent)
                move.source.chmod(mode)
                journal.rename(parked, move.target)
            else:
                journal.makedirs(move.target.parent)
                journal.rename(move.source, move.target)
    except BaseException as error:
        stuck = journal.rollback()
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
        beside = next(folder for folder in root.parents if folder.is_dir())
        stage = Path(tempfile.mkdtemp(dir=beside, prefix=f".{root.name}.epicycle-"))
        launcher.version_folder(stage / version, version, commit, releases)
    except BaseException as error:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if isinstance(error, OSError):
            raise Failure(f"cannot place the version folder of {version} beside {root}, and moved nothing: "
                          f"{error}") from error
        raise
    return stage


def joined(specs, directory, cwd):
    """(the workspace root or None where none is known, the workspace it holds or None, a Move per
    checkout, the Refusals found) of the checkouts of specs joining one workspace at directory,
    default: the folder each sits in."""
    refusals, found = [], []  # found: (Spec, its checkout's root)
    for item in specs:
        target = (cwd / item.value).resolve()
        top = layout.checkout_root(target) if target.exists() else None
        if top is None and target.exists() and is_bare(target):
            refusals.append(Refusal(f"{target} {BARE}"))
        elif top is None:
            refusals.append(Refusal(f"{target} is no git checkout", "name a checkout's folder"))
        elif bare_refusal(top):
            refusals.append(Refusal(bare_refusal(top)))
        elif not is_primary(top):
            refusals.append(Refusal(no_primary(top)))
        else:
            found.append((item, top))
    if directory is None:
        parents = sorted({top.parent for _, top in found})
        if len(parents) > 1:
            refusals.append(Refusal(f"the checkouts sit in {', '.join(map(str, parents))}",
                                    "name the workspace's folder: --dir <dir>"))
        if len(parents) != 1:
            return None, None, [], refusals
        root = parents[0]
    else:
        root = (cwd / directory).resolve()
    held = layout.find_workspace(root)
    workspace = config.load_workspace(root) if held == root else None
    if held and held != root:
        refusals.append(Refusal(f"{root} sits in the workspace {held}", f"join it: --dir {held}"))
    elif held is None and layout.checkout_root(root):
        refusals.append(Refusal(f"{root} sits in the checkout {layout.checkout_root(root)}",
                                "pick a --dir outside it"))
    elif root.exists() and not root.is_dir():
        refusals.append(Refusal(f"{root} exists and is no folder"))
    moves, targets = [], {}
    for item, top in found:
        try:
            name = item.name or repo_name(origin_of(top))
        except Failure as error:
            refusals.append(Refusal(str(error)))
            continue
        target = root / layout.PRIMARY / name
        if workspace and name in workspace.repos:
            if top == layout.path(workspace, name).resolve():
                moves.append(Move(name, top, top))
            else:
                refusals.append(Refusal(f"the workspace {root} holds {name}", f"name the checkout: <name>={top}"))
            continue
        inside = layout.find_workspace(top)
        if inside:
            refusals.append(Refusal(f"{top} sits in the workspace {inside}", "name a checkout outside it"))
            continue
        if target in targets:
            refusals.append(Refusal(f"{targets[target]} and {top} each go to {target}",
                                    "name one: <name>=<path>"))
            continue
        targets[target] = top
        moves.append(Move(name, top, target))
    main = root / layout.PRIMARY
    plain = main.is_dir() and not main.is_symlink() and not (main / ".git").exists()
    if workspace is None and (main.exists() or main.is_symlink()) and not plain \
            and main not in {move.source for move in moves}:
        fix = (f"move it aside, or convert it too: epc convert <path>... {main}" if (main / ".git").exists()
               else "move it aside, then convert")
        refusals.append(Refusal(f"{main} exists, where the workspace holds its primary checkouts", fix))
    return root, workspace, first_into_main(moves, main), refusals


class Plan:
    """What a convert does, built before anything changes.

    root       the workspace root; None where the checkouts name none
    workspace  the workspace already at root the checkouts join; None for a new one
    moves      a Move per primary checkout, a checkout the workspace already lists staying
    new        the moves of the checkouts the config lists anew
    worktrees  repo name -> (path, lock reason or None) of each linked worktree of a new checkout
    remotes    repo name -> its remotes, of each new checkout
    refusals   each Refusal standing
    updates    what the user updates by hand after the moves
    pinned     the local_pin of a new workspace
    in_place   the workspace takes the folder of the checkout it converts
    """

    def __init__(self, root, workspace, moves, refusals, in_place=False):
        self.root, self.workspace, self.moves, self.refusals = root, workspace, moves, list(refusals)
        self.in_place = in_place
        held = workspace.repos if workspace else {}
        self.new = [move for move in moves if move.name not in held]
        self.worktrees = {move.name: linked_worktrees(move.source) for move in self.new}
        self.refusals += move_refusals(self.new, [found for listed in self.worktrees.values() for found in listed],
                                       "convert")
        self.refusals += [reason for move in self.new for reason in placement_refusals(move, self.new)]
        stray = moves and all(move.source != root for move in moves) and (root / CONFIG).is_file()
        if workspace is None and stray and layout.workspace_repos(root) is None:
            self.refusals.append(Refusal(f"{root / CONFIG} holds no repos", "move it aside, then convert"))
        self.remotes = {}
        for move in self.new:
            try:
                self.remotes[move.name] = remotes_of(move.source)
            except Failure as error:
                self.refusals.append(Refusal(str(error)))
        repos = {name: {"remotes": remotes} for name, remotes in self.remotes.items()}
        repos.update({name: entry for name, entry in held.items()})
        self.refusals += [Refusal(problem) for problem in config.workspace_problems({"repos": repos})]
        self.pinned = None if workspace else local_pin([move.source for move in moves])
        self.updates = self.hand_updates()

    def hand_updates(self):
        moving = [move for move in self.new if move.moves]
        if not moving:
            return []
        out = ["update by hand the absolute paths naming the old checkout paths in scripts and aliases, and editor "
               "settings naming the old repo root"]
        for move in moving:
            for name, url, named in relative_remotes(move.source, self.remotes.get(move.name, {})):
                out.append(f"the remote {name} of {move.name} names {url}, relative to {move.source}; point it at "
                           f"{named}: git -C {shlex.quote(str(move.target))} remote set-url {name} "
                           f"{shlex.quote(str(named))}")
        out.append(f"a session at {self.root} loads the workspace's harness; each repo's own {REPO_ONLY} stay in its "
                   "checkout under main and load in a session opened there alone: move what the workspace needs to "
                   "its root")
        if self.in_place:
            out.append(f"open sessions at {self.root}; they keep their path, and with it their memory")
        else:
            out.append(f"open sessions at {self.root}, the workspace")
        return out

    def lines(self):
        """The plan as printed, a line each."""
        out = [f"the checkouts join the workspace {self.root}" if self.workspace
               else f"{self.root} becomes the workspace" if self.root else "the workspace's folder is unknown"]
        for move in self.moves:
            out.append(f"move {move.source} to {move.target}" if move.moves
                       else f"keep {move.source} where it is")
            for path, _ in self.worktrees.get(move.name, []):
                after = moved_path(path, self.moves)
                if after != path:
                    out.append(f"the linked worktree {path} moves with the checkout to {after}")
        if self.remotes:
            out.append(f"list {', '.join(self.remotes)} in {self.root / CONFIG}")
        if self.workspace is None:
            version = self.pinned[0] if self.pinned else "the newest release"
            out.append(f"pin the workspace at {version}")
        out += self.updates
        return out + [f"refused: {refusal}" for refusal in self.refusals]

    def run(self, releases):
        """Executes the plan: places the version folder, moves the checkouts, repairs their linked
        worktrees, writes the config and lays the workspace out."""
        root = self.root
        version, commit = resolved_pin(self.pinned, releases) if self.workspace is None else (None, None)
        stage = stage_version(root, version, commit, releases) if self.workspace is None else None
        try:
            for move in self.new:
                for pid, command in (holders(move.source) if move.moves else []):
                    print(f"epc: warning: process {pid} ({command}) works in {move.source}; it follows the checkout "
                          f"to {move.target}", file=sys.stderr)
            move_checkouts(self.moves)
            for move in self.new:
                repair(move.target, [(path, moved_path(path, self.moves)) for path, _ in self.worktrees[move.name]])
            if stage is not None:
                placed = root / layout.VERSIONS / version
                if not placed.exists():
                    placed.parent.mkdir(exist_ok=True)
                    os.rename(stage / version, placed)
        finally:
            if stage is not None:
                shutil.rmtree(stage, ignore_errors=True)
        if self.workspace is None:
            if write_config(root, self.remotes, version, commit):
                print(f"epc: wrote {root / CONFIG}")
        elif self.remotes:
            add_to_config(root, self.remotes)
            print(f"epc: added {', '.join(self.remotes)} to {root / CONFIG}")
        finish(root, releases)
        outside_worktrees(root, [moved_path(path, self.moves) for listed in self.worktrees.values()
                                 for path, _ in listed])
        if self.workspace is not None:
            from . import worktree  # worktree imports this module
            for name in self.remotes:
                worktree.add_peers(root, name)
        return 0


def relay_out(held, dry_run, releases):
    """Lays the workspace held out again, repairing each repo's linked worktrees."""
    if dry_run:
        print(f"epc: {held} is already the workspace; convert lays it out again")
        print("epc: a dry run: changed nothing")
        return 0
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


def convert(paths=(), directory=None, dry_run=False, cwd=None, releases=None):
    """Converts the checkouts of the [<name>=]<path> arguments paths (default: the current
    directory). One path, without directory: the checkout holding it, or the folder of checkouts it
    names, becomes a workspace in place; a workspace already there is laid out again. Several, or a
    directory: each joins one workspace at directory (default: the folder each sits in), an existing
    one included. Builds the Plan first; dry_run prints it and changes nothing, exiting 1 where a
    refusal stands; a run refuses on any refusal, else prints the plan and executes it."""
    cwd = Path(cwd or Path.cwd())
    specs = [spec(path, url=False) for path in paths] or [Spec(".", None, ".")]
    if len(specs) == 1 and directory is None:
        target = (cwd / specs[0].value).resolve()
        if not target.is_dir():
            raise Failure(f"{target} is no folder")
        held = layout.find_workspace(target)
        if held:
            return relay_out(held, dry_run, releases)
        root, moves, refusals = in_place(target, specs[0].name)
        plan = Plan(root, None, moves, refusals, in_place=True)
    else:
        plan = Plan(*joined(specs, directory, cwd))
    if dry_run:
        for line in plan.lines():
            print(f"epc: {line}")
        if plan.refusals:
            raise Failure(f"the dry run changed nothing; {len(plan.refusals)} refused, each named above with its fix")
        print("epc: a dry run: changed nothing")
        return 0
    if plan.refusals:
        raise Failure("; ".join(map(str, plan.refusals)))
    for line in plan.lines():
        print(f"epc: {line}")
    sys.stdout.flush()
    return plan.run(releases)


# --- repo add ----------------------------------------------------------------------------------


def clone_into(url, path, cwd):
    """Clones url, as given in cwd, into path; git leaves nothing at path where it fails."""
    git("clone", "-q", "--", url, str(path), cwd=cwd)
    return git("remote", "get-url", "origin", cwd=path)


def add_to_config(root, repos):
    """Lists each repo of repos, name -> its remotes, remote name -> URL, in the repos of the
    workspace's epicycle.json at root."""
    path = Path(root) / CONFIG
    data = json.loads(path.read_text(encoding="utf-8"))
    for name, remotes in repos.items():
        data["repos"][name] = {"remotes": remotes}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def checked_clone(url, path, name, cwd, held):
    """Clones url into path as the repo name and returns its origin; a clone whose own
    epicycle.json or hooks the shims refuse, or whose origin held, origin -> repo name, holds, is
    removed, naming the repo."""
    origin = clone_into(url, path, cwd)
    try:
        if origin in held:
            raise config.ConfigError(f"the workspace holds its origin {origin} as {held[origin]}")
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


def clone_all(specs, root, cwd, held):
    """Clones each of specs into <root>/main/<name>, checking each, and returns name -> origin; any
    failure removes every clone made. held: origin -> repo name of the repos already listed."""
    held, origins, made = dict(held), {}, []
    try:
        for found in specs:
            target = root / layout.PRIMARY / found.name
            target.parent.mkdir(parents=True, exist_ok=True)
            origin = checked_clone(found.value, target, found.name, cwd, held)
            made.append(target)
            origins[found.name] = origin
            held[origin] = found.name
            print(f"epc: cloned {found.value} into {target}")
    except BaseException:
        for target in made:
            shutil.rmtree(target, ignore_errors=True)
        raise
    return origins


def repo_add(urls, cwd=None, releases=None):
    """Adds the repos of the [<name>=]<url> arguments urls to the workspace holding cwd, each named
    for the URL where no name is given: clones every one into main/<name> and checks it before
    listing any, lists them in the config, lays the workspace out once and gives each feature and
    task folder made with the default peers a peer of each. A repo the workspace already lists
    keeps its checkout."""
    cwd = Path(cwd or Path.cwd())
    given = " ".join(urls)
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(f"runs inside a workspace; build one from the repo: epc clone {given}")
    specs = [spec(url) for url in urls]
    twin = twin_specs(specs)
    if twin:
        raise Failure(twin)
    workspace = config.load_workspace(root)
    new = []
    for found in specs:
        rename = f"; name the new repo: epc repo add {other_name(found.value, found.name)}={found.value}"
        if found.name in workspace.repos:
            check_listed(workspace, found.name, found.value, cwd, "the workspace", rename)
            continue
        twin = next((held for held in workspace.repos if held.lower() == found.name.lower()), None)
        if twin:
            raise Failure(f"the workspace holds {twin}, one name with {found.name} ignoring case{rename}")
        shared = next((held for held, entry in workspace.repos.items()
                       if same_origin(found.value, config.origin(entry), cwd)), None)
        if shared:
            raise Failure(f"the workspace holds {found.value} as {shared}")
        target = root / layout.PRIMARY / found.name
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} exists")
        new.append(found)
    for found in specs:
        if found not in new:
            listed_repo(workspace, found.name, found.value, cwd, "the workspace")
    origins = clone_all(new, root, cwd, {config.origin(entry): name for name, entry in workspace.repos.items()})
    if origins:
        add_to_config(root, {name: {"origin": origin} for name, origin in origins.items()})
        print(f"epc: added {', '.join(origins)} to {root / CONFIG}")
    finish(root, releases)
    from . import worktree  # worktree imports this module
    failed = []
    for name in origins:
        try:
            worktree.add_peers(root, name)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0
