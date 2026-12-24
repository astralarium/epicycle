"""Builds a workspace around its primary checkouts and keeps its config, pin and harness."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Literal
from typing import TypeVar
from typing import overload

from . import config
from . import harness
from . import hooks
from . import launcher
from . import layout
from .git import Failure
from .git import branch_config
from .git import git
from .git import has_ref
from .git import read_git

if TYPE_CHECKING:
    from . import provider

R = TypeVar("R")

CONFIG = layout.CONFIG
# Seconds --fork waits for the host to serve each fork; the first pause between reads,
# doubling up to FORK_PAUSE_MAX.
FORK_WAIT = 300
FORK_PAUSE = 0.25
FORK_PAUSE_MAX = 5


def repo_name(url: str) -> str:
    name = re.sub(r"/+\.git/*$", "", url.rstrip("/"))
    name = re.split(r"[/:]", name)[-1]
    name = name[: -len(".git")] if name.endswith(".git") else name
    if not config.names_repo_folder(name):
        raise Failure(
            f"{url} takes the repo name {name!r}, which names no repo folder: {config.REPO_NAME_RULE}"
        )
    return name


def other_name(url: str, name: str) -> str:
    parts = re.split(r"[/:]", url.rstrip("/"))
    owner = parts[-2] if len(parts) > 1 else ""
    return f"{owner}-{name}" if owner and config.names_repo_folder(f"{owner}-{name}") else "<name>"


def same_origin(url: str, origin: str, cwd: str | Path) -> bool:
    """url, as given in cwd, names origin, as git reads it: the same text, the same local path,
    or the same text once git's insteadOf rewrites url."""
    if url == origin:
        return True
    local = Path(cwd) / url
    if local.exists():
        return local.resolve() == Path(origin).resolve()
    return read_git("ls-remote", "--get-url", url, cwd=cwd) == origin


def local_pin(
    primaries: Iterable[str | Path],
    pins: Iterable[tuple[str | None, ...]] = (),
) -> tuple[str | None, ...] | None:
    """(version, commit or None) the primaries name, read from disk, with pins,
    (version, commit) read elsewhere.
    The newest release a primary or pins names; None if none names one."""
    pins = [*pins, *(launcher.read_pin(primary) for primary in primaries)]
    pins = [
        (version, commit) for version, commit in pins if launcher.RELEASE.fullmatch(version or "")
    ]
    return max(pins, key=lambda found: launcher.release_order(found[0])) if pins else None


def resolved_pin(
    found: tuple[str | None, ...] | None, releases: launcher.Releases | None = None
) -> tuple[str | None, ...]:
    """(version, commit) of a local_pin: its commit resolved where missing,
    the newest release for None."""
    if found is not None and found[1]:
        return found
    releases = releases or launcher.Releases()
    if found is None:
        return releases.newest()
    assert found[0] is not None
    return found[0], releases.resolve(found[0])


def pin(
    primaries: Iterable[str | Path], releases: launcher.Releases | None = None
) -> tuple[str | None, ...]:
    return resolved_pin(local_pin(primaries), releases)


def write_config(
    root: str | Path, repos: dict[str, dict[str, str]], version: str | None, commit: str | None
) -> bool:
    """Writes the workspace's epicycle.json at root: repos, name -> its remotes, remote name -> URL,
    and the pin.
    A config in place is kept; returns whether it wrote one."""
    path = Path(root) / CONFIG
    if path.exists():
        return False
    data = {
        "repos": {name: {"remotes": remotes} for name, remotes in repos.items()},
        "version": version,
    }
    if commit:
        data["commit"] = commit
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def run_keeping_shims(root: str | Path, run: Callable[[], R], passed: Callable[[R], bool]) -> R:
    """The result of run, a command of the repo's in root, followed by hooks.keep_shims.
    A failure of keep_shims raises Failure where passed holds for the result;
    else it is printed, and the command's own failure stands."""
    good = False
    try:
        result = run()
        good = passed(result)
        return result
    finally:
        try:
            hooks.keep_shims(root)
        except config.ConfigError as error:
            if good:
                raise Failure(str(error)) from None
            print(f"epc: {error}", file=sys.stderr, flush=True)


def run_checkout(
    workspace: layout.Workspace, repo: str, root: str | Path, key: str
) -> config.Config:
    """Runs checkout.<key> of the checkout of repo at root, from root; returns the Config it read.
    A non-zero exit, or a config the kit refuses, raises Failure naming the checkout."""
    try:
        commands = config.checkout_commands(workspace, repo, root)
    except config.ConfigError as error:
        raise Failure(f"cannot run checkout.{key} in {root}: {error}") from None
    command = commands.checkout.get(key)
    if command:

        def start() -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(command, shell=True, cwd=root, env=config.project_env())

        if key == "setup":
            run = run_keeping_shims(root, start, lambda ran: ran.returncode == 0)
        else:
            run = start()
        if run.returncode != 0:
            raise Failure(f"checkout.{key} exited {run.returncode} in {root}: {command}")
    return commands


def setup(workspace: layout.Workspace, repo: str, root: str | Path) -> config.Config:
    return run_checkout(workspace, repo, root, "setup")


def teardown(workspace: layout.Workspace, repo: str, root: str | Path) -> None:
    """Runs the checkout.teardown of the checkout of repo at root, from root;
    a folder gone skips it."""
    if Path(root).is_dir():
        run_checkout(workspace, repo, root, "teardown")


# gh's default repo: the remote whose remote.<name>.gh-resolved is set;
# `gh repo set-default` writes base,
# an owner/repo value names that repo.
GH_RESOLVED = "gh-resolved"
# The remotes gh reads first, in its order, matched case-blind; the rest follow in git's order.
GH_RANK = ("upstream", "github", "origin")


def gh_resolved(checkout: str | Path) -> dict[str, str]:
    found = read_git("config", "--get-regexp", rf"^remote\..*\.{GH_RESOLVED}$", cwd=checkout) or ""
    held = {}
    for line in found.splitlines():
        key, _, value = line.partition(" ")
        held[key[len("remote.") : -len(f".{GH_RESOLVED}")]] = value
    rank = {name: index for index, name in enumerate(GH_RANK)}
    return dict(sorted(held.items(), key=lambda item: rank.get(item[0].lower(), len(GH_RANK))))


def set_gh_default(checkout: str | Path) -> None:
    remotes = git("remote", cwd=checkout).splitlines()
    if "origin" not in remotes or len(remotes) < 2 or gh_resolved(checkout):
        return
    git("config", f"remote.origin.{GH_RESOLVED}", "base", cwd=checkout)
    print(f"epc: made origin gh's default repo in {checkout}")


def gh_default_problem(checkout: str | Path) -> str | None:
    held = gh_resolved(checkout)
    if not held:
        return None
    picked, value = next(iter(held.items()))
    if picked == "origin" and value == "base":
        return None
    at = f"git -C {shlex.quote(str(checkout))} config"
    fix = [
        f"{at} --unset-all {shlex.quote(f'remote.{name}.{GH_RESOLVED}')}"
        for name in held
        if name != "origin"
    ]
    fix.append(f"{at} remote.origin.{GH_RESOLVED} base")
    named = (
        f"the remote {picked}"
        if value == "base"
        else f"{value}, from remote.{picked}.{GH_RESOLVED}"
    )
    return (
        f"gh's default repo is {named}, and agents work in origin; make it origin: "
        + " && ".join(fix)
    )


def lay_out(root: str | Path, releases: launcher.Releases | None = None) -> layout.Workspace:
    """Completes the workspace at root around its primary checkouts:
    places the version folder its config pins,
    writes the shims of each present primary holding its own epicycle.json and the harness,
    then runs each present primary's setup and makes origin gh's default repo;
    a failing setup raises Failure once every setup has run.
    Returns the workspace."""
    workspace = config.load_workspace(Path(root).resolve())
    if workspace.version and workspace.version != layout.MAIN:
        launcher.workspace_release(workspace, workspace.version, workspace.commit, releases)
    primaries = {
        repo: layout.path(workspace, repo)
        for repo in workspace.repos
        if (layout.path(workspace, repo) / ".git").exists()
    }
    for primary in primaries.values():
        if (primary / CONFIG).is_file():
            hooks.write_shims(primary)
    harness.write(workspace)
    failed = []
    for repo, primary in primaries.items():
        try:
            setup(workspace, repo, primary)
        except Failure as error:
            failed.append(str(error))
        try:
            set_gh_default(primary)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return workspace


def finish(root: Path, releases: launcher.Releases | None) -> int:
    workspace = lay_out(root, releases)
    pinned = (
        f"{workspace.version} ({launcher.short(workspace.commit)})"
        if workspace.commit
        else workspace.version
    )
    print(f"epc: the workspace {root} runs {pinned}")
    return 0


class Spec:
    """A [<name>=]<url> or [<name>=]<path> argument.

    name   the repo name before an equals sign; else the URL's last segment, or None for a path
    value  the URL or path
    given  the argument as written
    """

    def __init__(self, given: str, name: str | None, value: str) -> None:
        self.given, self.name, self.value = given, name, value


class Named(Spec):
    """A Spec whose name is known."""

    name: str


@overload
def spec(given: str, url: Literal[True] = True) -> Named: ...
@overload
def spec(given: str, url: Literal[False]) -> Spec: ...
def spec(given: str, url: bool = True) -> Spec:
    head, equals, rest = given.partition("=")
    if equals and head and "/" not in head and ":" not in head:
        if not config.names_repo_folder(head):
            raise Failure(f"{head!r} names no repo folder: {config.REPO_NAME_RULE}")
        return Named(given, head, rest)
    return Named(given, repo_name(given), given) if url else Spec(given, None, given)


def twin_specs(specs: list[Named]) -> str | None:
    names, values = {}, {}
    for found in specs:
        held = names.setdefault(found.name.lower(), found)
        if held is not found:
            return f"{held.given} and {found.given} each take the name {found.name}; name one: <name>=<url>"
        held = values.setdefault(found.value, found)
        if held is not found:
            return f"{found.value} is given twice"
    return None


def init(
    path: str | Path | None = None,
    cwd: str | Path | None = None,
    releases: launcher.Releases | None = None,
) -> int:
    cwd = Path(cwd or Path.cwd())
    root = (cwd / (path or ".")).resolve()
    held = layout.find_workspace(root)
    if held:
        raise Failure(f"{root} sits in the workspace {held}; run `epc repo add <url>` there")
    top = layout.checkout_root(root)
    if top:
        raise Failure(
            f"{root} sits in the checkout {top}; init a workspace outside {top}, or run "
            f"`epc convert {shlex.quote(str(top))}`"
        )
    if root.exists() and not root.is_dir():
        raise Failure(f"{root} exists and is no folder")
    if (root / CONFIG).exists():
        raise Failure(f"{root / CONFIG} exists and holds no repos; move it aside, then init")
    root.mkdir(parents=True, exist_ok=True)
    write_config(root, {}, *pin([], releases))
    print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)


def clone(
    urls: Sequence[str],
    path: str | Path | None = None,
    cwd: str | Path | None = None,
    releases: launcher.Releases | None = None,
    fork: bool = False,
) -> int:
    """Builds a workspace at path from the [<name>=]<url> arguments urls, as init then repo add.
    path defaults to the repo's name with one URL.
    The pin: the newest release a repo pins, else the newest release.
    A workspace already holding each repo keeps its checkouts and config.
    With fork, each URL is an upstream, as repo add does."""
    cwd = Path(cwd or Path.cwd())
    given = " ".join(urls)
    add = f"epc repo add {'--fork ' if fork else ''}{given}"
    if layout.find_workspace(cwd):
        raise Failure(f"runs outside a workspace; run `{add}` in this workspace")
    specs = [spec(url) for url in urls]
    twin = twin_specs(specs)
    if twin:
        raise Failure(twin)
    if path is None and len(specs) > 1:
        raise Failure(
            f"takes --dir <dir> with several repos: the workspace's folder; run `epc clone {given} --dir <dir>`"
        )
    root = (cwd / (path or specs[0].name)).resolve()
    held = layout.find_workspace(root)
    if held and held != root:
        raise Failure(f"{root} sits in the workspace {held}; run `{add}` there")
    if held:
        workspace = config.load_workspace(root)
        unlisted = [found.given for found in specs if found.name not in workspace.repos]
        if unlisted:
            raise Failure(
                f"{root} is a workspace without {', '.join(s.name for s in specs if s.name not in workspace.repos)}; "
                f"run `epc repo add {'--fork ' if fork else ''}{' '.join(unlisted)}` there"
            )
        for found in specs:
            rename = (
                f"; run `epc repo add --fork {other_name(found.value, found.name)}={found.value}`"
            )
            url = listed_origin(workspace, found, cwd, root, rename) if fork else found.value
            listed_repo(workspace, found.name, url, cwd, root)
        return finish(root, releases)
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise Failure(f"{root} exists and is no empty folder")
    upstreams = {}
    if fork:
        rerun = f"epc clone --fork {given}" + (f" --dir {shlex.quote(str(path))}" if path else "")
        specs, upstreams = take_forks(specs, cwd, rerun)
    made = not root.exists()
    root.mkdir(parents=True, exist_ok=True)
    try:
        added = clone_all(specs, root, cwd, {}, upstreams)
        pinned = pin([root / layout.PRIMARY / found.name for found in specs], releases)
    except BaseException:
        shutil.rmtree(root if made else root / layout.PRIMARY, ignore_errors=True)
        raise
    write_config(root, added, *pinned)
    print(f"epc: wrote {root / CONFIG}")
    return finish(root, releases)


def listed_repo(
    workspace: layout.Workspace,
    name: str,
    url: str,
    cwd: str | Path,
    holder: str | Path,
    hint: str = "",
) -> None:
    """Keeps the primary checkout of the repo name, which the workspace lists,
    cloning url into its place where it is missing; refuses url as another origin,
    naming the workspace as holder and the way out as hint."""
    check_listed(workspace, name, url, cwd, holder, hint)
    primary = layout.path(workspace, name)
    if not (primary / ".git").exists():
        primary.parent.mkdir(parents=True, exist_ok=True)
        clone_into(url, primary, cwd)
        print(f"epc: cloned {url} into {primary}")


def listed_origin(
    workspace: layout.Workspace, found: Named, cwd: str | Path, holder: str | Path, hint: str = ""
) -> str:
    """The origin of the repo found names,
    which the workspace lists with found's URL as its upstream.
    Refuses an entry from that URL itself, an entry listing no upstream (the refusal names
    the edit that lists found's URL) and another upstream;
    each refusal names the workspace as holder and the way out, "; <fix>", as hint."""
    entry = workspace.repos[found.name]
    upstream = config.upstream(entry)
    if upstream is None and same_repo(found.value, config.origin(entry), cwd):
        primary = layout.path(workspace, found.name)
        raise Failure(
            f"{holder} holds {found.name} from {found.value}, the upstream itself; to work in the user's "
            f"fork, list it as origin and {found.value} as {config.UPSTREAM} in repos.{found.name}.remotes "
            f"of {workspace.root / CONFIG}, run `git -C {shlex.quote(str(primary))} remote set-url "
            f"origin <fork>` to point the checkout at the fork, then run `epc sync`"
        )
    if upstream is None:
        other = f"; else {hint[2:]}" if hint else ""
        raise Failure(unlisted_upstream(workspace, found.name, found.value, holder, other))
    if not same_repo(found.value, upstream, cwd):
        raise Failure(
            f"{holder} holds {found.name} listing upstream {upstream}, and {found.value} is another "
            f"upstream{hint}"
        )
    return config.origin(entry)


def unlisted_upstream(
    workspace: layout.Workspace, name: str, upstream: str, holder: str | Path, other: str = ""
) -> str:
    return (
        f"{holder} holds {name} from {config.origin(workspace.repos[name])} listing no upstream; where it is "
        f"the fork of {upstream}, set repos.{name}.remotes.{config.UPSTREAM} to {upstream} in "
        f"{workspace.root / CONFIG}, then run `epc sync`{other}"
    )


def same_repo(url: str, origin: str, cwd: str | Path) -> bool:
    """url, as given in cwd, names the repo of origin: one owner/repo on one code host,
    ignoring case, or same_origin."""
    from . import provider

    (host, repo), (held_host, held) = provider.provider(url), provider.provider(origin)
    if host is not None and held_host is host:
        assert repo is not None and held is not None
        if repo.lower() == held.lower():
            return True
    return same_origin(url, origin, cwd)


def check_listed(
    workspace: layout.Workspace,
    name: str,
    url: str,
    cwd: str | Path,
    holder: str | Path,
    hint: str = "",
) -> None:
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


def install(
    root: str | Path,
    version: str | None = None,
    update: bool = False,
    releases: launcher.Releases | None = None,
) -> int:
    """Pins the workspace at root and writes its harness: at version where given;
    else update moves to the newest release and install keeps the pin,
    else takes the newest release.
    Places the version folder; each repo keeps its own pin."""
    root = Path(root).resolve()
    workspace = config.load_workspace(root)
    before = workspace.version
    if before == layout.MAIN and not version:
        if update:
            raise Failure(
                f"{Path(root) / CONFIG} pins {layout.MAIN}, which runs the kit's primary checkout; "
                "it moves with that checkout"
            )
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
        print(
            f"epc: the workspace moved from {before or 'no pin'} to {version} ({launcher.short(commit)}); "
            "each repo keeps its own pin"
        )
    else:
        print(f"epc: the workspace runs {version} ({launcher.short(commit)})")
    if launcher.same_kit(tree, harness.KIT):
        return write_harness(root)
    # Each version writes the harness by its own rules.
    command = tree / launcher.COMMAND
    env = dict(config.project_env(), **{launcher.INSTALLER: "1"})
    sys.stdout.flush()
    return subprocess.run([str(command), "install"], cwd=root, env=env).returncode


def write_harness(root: str | Path) -> int:
    harness.write(config.load_workspace(Path(root).resolve()))
    return 0


class Move:
    """A rename of the conversion: a checkout it places.

    name    the repo's name in the workspace config
    source  where the checkout sits
    target  its final path; source where it stays
    """

    def __init__(self, name: str, source: Path, target: Path) -> None:
        self.name, self.source, self.target = name, source, target

    @property
    def moves(self) -> bool:
        return self.source != self.target


class Refusal:
    """A reason the conversion cannot run, with its fix.

    user  the user applies the fix: it moves, renames or finishes the user's work, or takes a value
          only the user knows; else the agent applies it
    """

    def __init__(self, reason: str, fix: str | None = None, user: bool = False) -> None:
        self.reason, self.fix, self.user = reason, fix, user

    def __str__(self) -> str:
        return f"{self.reason}; {self.fix}" if self.fix else self.reason


class NoOrigin(Failure):
    """A repo has no origin remote."""


class OriginRefusal(Refusal):
    """A checkout without origin; the user names its URL."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason, user=True)


def failure_refusal(error: Exception) -> Refusal:
    return OriginRefusal(str(error)) if isinstance(error, NoOrigin) else Refusal(str(error))


class Journal:
    """The changes a run made, each recorded before it is made with its undo,
    undone in reverse order."""

    def __init__(self) -> None:
        self.steps = []  # (undo, label, renamed): undo holds where the change was never made
        self.first = {}  # path a rename moved something to -> where that first sat

    def step(self, undo: Callable[[], object], label: str) -> None:
        """Records a change about to be made, undone by calling undo; label names the change,
        which stays where undo fails.
        A signal interrupting caught stops the run here."""
        raise_caught()
        self.steps.append((undo, label, False))

    def rename(self, source: Path, target: Path) -> None:
        raise_caught()
        first = self.first.get(source, source)
        self.first[target] = first
        self.steps.append((lambda: rename_back(source, target), f"{first} sits at {target}", True))
        os.rename(source, target)

    def mkdir(self, folder: Path) -> None:
        raise_caught()
        self.steps.append((lambda: rmdir_made(folder), f"{folder} stays", False))
        folder.mkdir()

    def makedirs(self, folder: Path) -> None:
        missing = [folder, *folder.parents]
        missing = missing[: next(i for i, f in enumerate(missing) if f.exists())]
        for found in reversed(missing):
            self.mkdir(found)

    def rollback(self) -> list[str]:
        """Undoes every step; returns the label of each one whose undo fails,
        a rename's "<path> sits at <where>", any other's with its error."""
        stuck = []
        for undo, label, renamed in reversed(self.steps):
            try:
                undo()
            except Exception as error:
                stuck.append(label if renamed else f"{label} ({error})")
        self.steps, self.first = [], {}
        return stuck


def rename_back(source: Path, target: Path) -> None:
    """Undoes the rename of source to target: none where target is absent, the rename never made;
    an OSError where source exists again beside it."""
    if not os.path.lexists(target):
        return
    if os.path.lexists(source):
        raise FileExistsError(source)
    os.rename(target, source)


def rmdir_made(folder: Path) -> None:
    with contextlib.suppress(OSError):
        folder.rmdir()


def git_at(path: str | Path) -> str:
    """The git option naming the repo at path in a printed command: --git-dir for a bare repo,
    which safe.bareRepository=explicit reads only through that option, else -C."""
    return (
        f"--git-dir={shlex.quote(str(path))}"
        if config.bare_args(path)
        else f"-C {shlex.quote(str(path))}"
    )


def is_primary(folder: Path) -> bool:
    return (folder / ".git").is_dir()


def origin_of(checkout: str | Path) -> str:
    try:
        return git("remote", "get-url", "origin", cwd=checkout)
    except Failure:
        raise NoOrigin(
            f"{checkout} has no origin; run `git -C {shlex.quote(str(checkout))} remote add origin <url>`"
        ) from None


def remotes_of(checkout: str | Path) -> dict[str, str]:
    remotes = {"origin": origin_of(checkout)}
    for remote in git("remote", cwd=checkout).splitlines():
        remotes.setdefault(remote, git("remote", "get-url", remote, cwd=checkout))
    return remotes


def is_relative_path(url: str) -> bool:
    colon, slash = url.find(":"), url.find("/")
    return (
        "://" not in url
        and not (colon != -1 and (slash == -1 or colon < slash))
        and not os.path.isabs(url)
    )


def relative_remotes(checkout: Path, remotes: dict[str, str]) -> list[tuple[str, str, Path]]:
    return [
        (name, url, (checkout / url).resolve())
        for name, url in remotes.items()
        if is_relative_path(url)
    ]


def is_bare(gitdir: str | Path) -> bool:
    """Whether core.bare is true in the repo of gitdir, read through git,
    so a config.worktree under extensions.worktreeConfig counts;
    False where gitdir holds no repo."""
    run = subprocess.run(
        ["git", f"--git-dir={gitdir}", "config", "--type=bool", "--get", "core.bare"],
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    return run.returncode == 0 and run.stdout.strip() == "true"


def bare_common(top: Path | None, target: Path) -> Path | None:
    """The bare repo of the checkout at top, its .git a bare repo or naming one,
    or where top is None, of target, a bare repo itself; None for any other."""
    if top is None:
        return target if is_bare(target) else None
    gitdir = layout.gitdir_of(top)
    common = layout.common_dir(gitdir) if gitdir else None
    return common if common is not None and is_bare(common) else None


def bare_home(common: Path) -> Path:
    """The folder a bare repo stands for: the folder holding it as .git or naming it in a .git file;
    else the bare repo itself."""
    parent = common.parent
    if common.name == ".git" or (
        (parent / ".git").is_file() and layout.gitdir_of(parent) == common
    ):
        return parent
    return common


def bare_in_folder(folder: Path) -> list[Refusal]:
    """The refusal of each bare repo folder and its main hold,
    by itself or through a checkout whose .git is or names one:
    a folder of checkouts converts no bare repo."""
    main = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    held += [] if is_primary(main) else layout.subfolders(main, dot=False)
    out = []
    for sub in held:
        common = bare_common(sub if (sub / ".git").exists() else None, sub)
        if common is None:
            continue
        named = (
            f"{sub} is a bare repo"
            if common == sub
            else f"the repo of {sub}, {common}, is a bare repo"
        )
        out.append(Refusal(named, f"run `epc convert --worktrees {bare_home(common)}`"))
    return out


def no_primary(top: Path) -> Refusal:
    """The refusal of the checkout at top whose .git is a file: a linked worktree names its primary,
    or the move into the workspace its primary sits in."""
    gitdir = layout.gitdir_of(top)
    common = layout.common_dir(gitdir) if gitdir else None
    if (
        gitdir
        and common
        and common.name == ".git"
        and gitdir.parent == common / "worktrees"
        and is_primary(common.parent)
    ):
        held = layout.find_workspace(common.parent)
        if held:
            return Refusal(
                f"{top} is a linked worktree of the workspace {held}",
                f"run `epc convert --worktrees {held}`",
                user=True,
            )
        return Refusal(
            f"{top} is a linked worktree", f"run `epc convert {shlex.quote(str(common.parent))}`"
        )
    return Refusal(
        f"{top} is no primary checkout: its .git is a file",
        "convert a checkout whose .git is a folder",
    )


def held_checkouts(folder: Path) -> list[Path]:
    main = folder / layout.PRIMARY
    found = [f for f in layout.subfolders(folder, dot=False) if is_primary(f)]
    return found + (
        [] if is_primary(main) else [f for f in layout.subfolders(main, dot=False) if is_primary(f)]
    )


def in_place(target: Path, name: str | None = None) -> tuple[Path, list[Move], list[Refusal]]:
    """(the workspace root, a Move per primary checkout, the Refusals found).
    Converts the checkout holding target in place, named name where given,
    or the folder of checkouts target."""
    top = layout.checkout_root(target)
    common = bare_common(top, target)
    if common is not None:
        home = bare_home(common)
        try:
            name = name or repo_name(origin_of(common))
        except Failure as error:
            return home, [], [failure_refusal(error)]
        move, refusals = bare_move(name, common, home / layout.PRIMARY / name, "convert")
        return home, [move], refusals
    if top:
        if not is_primary(top):
            return top, [], [no_primary(top)]
        held = held_checkouts(target) if target != top else []
        if held:
            return (
                top,
                [],
                [
                    Refusal(
                        f"{target} sits in the checkout {top} and holds checkouts of its own: "
                        f"{', '.join(f.name for f in held)}",
                        f"to convert the checkout, run `epc convert {shlex.quote(str(top))}`; to convert the folder of "
                        f"checkouts, run `GIT_CEILING_DIRECTORIES={shlex.quote(str(target.parent))} epc convert {shlex.quote(str(target))}`",
                    )
                ],
            )
        try:
            name = name or repo_name(origin_of(top))
        except Failure as error:
            return top, [], [failure_refusal(error)]
        return top, [Move(name, top, top / layout.PRIMARY / name)], []
    main = target / layout.PRIMARY
    bare = bare_in_folder(target)
    if bare:
        return target, [], bare
    held = held_checkouts(target)
    if not held:
        return (
            target,
            [],
            [
                Refusal(
                    f"{target} is no git checkout and holds none",
                    "name a checkout or a folder of checkouts",
                )
            ],
        )
    moves = first_into_main([Move(f.name, f, main / f.name) for f in held], main)
    shared = [
        [move for move in moves if move.target == place]
        for place in dict.fromkeys(m.target for m in moves)
    ]
    shared = [
        f"{' and '.join(str(move.source) for move in group)} each go to {group[0].target}"
        for group in shared
        if len(group) > 1
    ]
    if shared:
        return target, [], [Refusal("; ".join(shared), "rename one, then convert", user=True)]
    return target, moves, []


def first_into_main(moves: list[Move], main: Path) -> list[Move]:
    """moves, the move of a checkout at main first: it moves into itself,
    emptying the folder the others move into."""
    return sorted(moves, key=lambda move: move.source != main)


class Listed:
    """A linked worktree as git lists it.

    path      where git records it
    branch    its branch; None where detached
    lock      its lock reason, "" for a lock without one; None where unlocked
    prunable  git reads it as missing
    """

    def __init__(self, path: Path) -> None:
        self.path, self.branch, self.lock, self.prunable = path, None, None, False


def bare_repo(path: Path) -> bool:
    return is_bare(path if config.bare_args(path) else path / ".git")


def worktree_list(checkout: str | Path) -> list[Listed]:
    """A Listed per linked worktree of the repo of checkout, a primary checkout,
    a bare repo or a linked worktree of one, but checkout itself."""
    run = subprocess.run(
        ["git", *config.bare_args(checkout), "worktree", "list", "--porcelain", "-z"],
        cwd=checkout,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    if run.returncode != 0:
        raise Failure(f"git worktree list in {checkout}: {run.stderr.strip()}")
    out, entry, first = [], None, True
    for field in run.stdout.split("\0"):
        if field.startswith("worktree "):
            entry = Listed(Path(field[len("worktree ") :]))
        elif not field:
            # Git run in a linked worktree lists a bare repo's own entry without "bare" where
            # core.bare lives in config.worktree.
            if entry is not None and not (first and bare_repo(entry.path)):
                out.append(entry)
            entry, first = None, False
        elif entry is None:
            continue
        elif field.startswith("branch refs/heads/"):
            entry.branch = field[len("branch refs/heads/") :]
        elif field == "locked" or field.startswith("locked "):
            entry.lock = field[len("locked ") :]
        elif field == "prunable" or field.startswith("prunable "):
            entry.prunable = True
        elif field == "bare":
            entry = None
    return [found for found in out if found.path.resolve() != Path(checkout).resolve()]


# Files in a worktree's git dir while an operation is under way.
OPERATIONS = {
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase",
    "MERGE_HEAD": "a merge",
    "BISECT_LOG": "a bisect",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
}


def operation_branch(git_dir: Path) -> str | None:
    """The branch an operation detached in the checkout whose git dir is git_dir:
    a rebase's or a bisect's; None for none."""
    for name, prefix in (
        ("rebase-merge/head-name", "refs/heads/"),
        ("rebase-apply/head-name", "refs/heads/"),
        ("BISECT_START", ""),
    ):
        try:
            text = (git_dir / name).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        if text.startswith(prefix) and text != prefix:
            return text[len(prefix) :]
    return None


def in_progress(git_dir: Path) -> list[str]:
    return sorted({name for path, name in OPERATIONS.items() if (git_dir / path).exists()})


def stranded_submodules(
    worktrees: Iterable[Path], moved: Callable[[Path], Path], then: str
) -> list[Refusal]:
    """A Refusal per linked worktree holding checked-out submodules
    whose way to its git dir the moves change:
    each submodule's .git file and core.worktree name the other relative to the depth they sit at.
    moved maps a path to where it sits after the moves."""
    out = []
    for path in worktrees:
        path = path.resolve()
        gitdir = layout.gitdir_of(path)
        if gitdir is None or not (gitdir / "modules").is_dir():
            continue
        if not git("submodule", "foreach", "--quiet", "--recursive", "pwd", cwd=path):
            continue
        if os.path.relpath(gitdir, path) != os.path.relpath(moved(gitdir), moved(path)):
            out.append(
                Refusal(
                    f"the worktree {path} holds submodules, which lose their git dirs in the move",
                    f"run `git -C {shlex.quote(str(path))} submodule deinit --all`, then {then}",
                    user=True,
                )
            )
    return out


def move_refusals(moves: list[Move], then: str) -> list[Refusal]:
    out = []
    for move in moves:
        gitdir = layout.gitdir_of(move.source)
        out += [
            Refusal(
                f"{move.source} is in the middle of {name}",
                f"finish or abort the {name[2:]}, then {then}",
                user=True,
            )
            for name in (in_progress(gitdir) if gitdir else [])
        ]
    for move in moves:
        out += [
            refusal
            for refusal in (parked_refusal(move, then), filesystem_refusal(move.source, move, then))
            if refusal
        ]
    return out


def parked_refusal(move: Move, then: str) -> Refusal | None:
    parked = aside(move.source)
    if (
        move.moves
        and move.source in move.target.parents
        and (parked.exists() or parked.is_symlink())
    ):
        return Refusal(f"{parked} exists", f"move it aside, then {then}", user=True)
    return None


def filesystem_refusal(path: Path, move: Move, then: str) -> Refusal | None:
    existing = next(folder for folder in move.target.parents if folder.exists())
    if move.moves and path.stat().st_dev != existing.stat().st_dev:
        return Refusal(
            f"{path} sits on another filesystem than {move.target}",
            f"move it to {existing}'s filesystem, or pick a --dir on its own, then {then}",
            user=True,
        )
    return None


def placement_refusals(move: Move, moves: list[Move]) -> list[Refusal]:
    """Each Refusal of the primary checkout of move taking its place: its target taken,
    outside the source of each of moves, which empties as it moves,
    its own epicycle.json or a hook of its own refused."""
    out = []
    if move.moves and taken(move.target, moves):
        out.append(Refusal(f"{move.target} exists"))
    fresh = isinstance(move, Bare) and move.fresh
    text = move.tree_file(CONFIG) if fresh else None
    if text is not None or (not fresh and (move.source / CONFIG).is_file()):
        try:
            config.loads(text) if text is not None else config.load(move.source)
            own = hooks.own_hook(move.common if fresh else move.source)
        except config.ConfigError as error:
            return out + [Refusal(str(error))]
        if own:
            out.append(
                Refusal(
                    f"{own} is a hook of the repo's own", "move it aside, then convert", user=True
                )
            )
    return out


def taken(target: Path, moves: Iterable[Move]) -> bool:
    """Whether something sits at target that stays there;
    the source of a move among moves holding target empties as it moves."""
    held = target.exists() or target.is_symlink()
    return held and not any(move.moves and move.source in target.parents for move in moves)


class Worktree(Move):
    """A linked worktree of a repo of the conversion, placed.

    path     where git records it
    branch   its branch, or the branch a rebase or bisect detached; None where detached
    lock     its lock reason, "" for a lock without one; None where unlocked
    home     its primary checkout's path before the moves
    primary  its primary checkout's final path
    source   where it sits once its primary has moved
    target   its place in the layout; source where it stays
    outside  sits outside the layout: a move places it, or a refusal names why none can
    missing  git records it at a path that holds nothing
    """

    def __init__(
        self, name: str, listed: Listed, home: Path, primary: Path, source: Path, missing: bool
    ) -> None:
        super().__init__(name, source, source)
        self.path, self.branch, self.lock = listed.path, listed.branch, listed.lock
        self.home, self.primary, self.missing, self.outside = home, primary, missing, False

    @property
    def peer(self) -> bool:
        return self.lock == layout.PEER_LOCK

    @property
    def shifts(self) -> bool:
        return self.path != self.target


def at_place(root: Path, names: Iterable[str], name: str, path: Path, branch: str | None) -> bool:
    """Whether path is a place of the repo name: outside .tasks, a worktree holding a branch
    is at its place in that branch's folder alone."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    laid, folder, task = layout.laid_out(layout.Workspace(root, dict.fromkeys(names)), parts)
    return laid == name and (task is not None or branch is None or folder == branch)


def folder_clash(
    root: Path,
    branch: str,
    folders: Iterable[str],
    leaves: Callable[[Path], bool] = lambda _: False,
) -> tuple[str, bool] | None:
    """(what branch's folder under root clashes with, whether that is a path on disk), or None.
    folders are the other branch folders.
    leaves tells whether the command moves a path away, which is then no clash."""
    parts = branch.split("/")
    for other in sorted(set(folders) - {branch}):
        differing = next(
            (pair for pair in zip(parts, other.split("/")) if pair[0] != pair[1]), None
        )
        # No differing part: one folder holds the other.
        if differing is None or differing[0].lower() == differing[1].lower():
            return f"the folder of the branch {other}", False
    path = root
    for part in parts:
        path /= part
        if leaves(path):
            continue
        # Behind a symlink the worktree would sit outside its place, or outside the workspace.
        if path.is_symlink():
            return f"the symlink {path}", True
        if not path.exists():
            break
        if not path.is_dir():
            return f"the file {path}", True
        if (path / ".git").exists():
            return f"the checkout {path}", True
        if is_bare(path):
            return f"the bare repo {path}", True
    return None


def branch_folder(root: Path, name: str, path: Path) -> str | None:
    """The branch folder of a worktree of the repo name at path; None where path is no place."""
    if root not in path.parents:
        return None
    workspace = layout.Workspace(root, {name: None})
    return layout.laid_out(workspace, path.relative_to(root).parts)[1]


def place_worktrees(
    root: Path, names: set[str], move: Move, listed: list[Listed], stale: dict[Path, Path]
) -> list[Worktree]:
    """A Worktree per Listed of listed, the linked worktrees of the primary checkout of move,
    each placed in the workspace at root holding the repos names:
    a peer and one at a place of the layout stay;
    any other one takes its branch folder, where it has one.
    stale: path git records -> the place of the layout holding that worktree."""
    out = []
    for found in listed:
        if isinstance(move, Bare) and move.fold and move.fold.path == found.path:
            continue  # a missing one, which fold_refusals names
        # A fold moves after the worktrees, which leave it from where they sit.
        source = stale.get(found.path) or moved_path(
            found.path, [] if isinstance(move, Bare) else [move]
        )
        missing = found.path not in stale and not found.path.exists()
        tree = Worktree(move.name, found, move.source, move.target, source, missing)
        if tree.peer or at_place(root, names, move.name, source, tree.branch):
            out.append(tree)
            continue
        tree.outside = True
        if tree.branch is None and not missing:
            gitdir = layout.gitdir_of(found.path)
            tree.branch = operation_branch(gitdir) if gitdir else None
        if not missing and tree.branch:
            with contextlib.suppress(layout.LayoutError):
                tree.target = layout.folder(layout.Workspace(root, {}), tree.branch) / move.name
        out.append(tree)
    return out


def inner_first(worktrees: Iterable[Worktree]) -> list[Worktree]:
    """worktrees, each one nested in another before it:
    an inner worktree moves out of its outer one's folder
    while that folder sits where the plan read it."""
    return sorted(worktrees, key=lambda tree: -len(tree.path.parts))


def final_path(path: Path, moves: Iterable[Move], worktrees: Iterable[Worktree]) -> Path:
    for tree in inner_first(worktrees):
        if tree.moves and (path == tree.path or tree.path in path.parents):
            return tree.target / path.relative_to(tree.path)
    return moved_path(path, moves)


def worktree_refusals(
    root: Path | None,
    worktrees: list[Worktree],
    moves: list[Move],
    then: str,
    standing: Iterable[str] = (),
) -> list[Refusal]:
    """Each Refusal of the linked worktrees: one outside the layout that cannot take a place,
    one missing where another of its repo moves, one that moves locked or mid-operation,
    two of one repo on one branch, a place taken,
    a move across filesystems, submodules a move strands,
    a branch folder folder_clash refuses.
    moves: the primary checkouts'.
    standing: the branch folders of the workspace's other worktrees."""
    out = []
    targets = {(tree.name, tree.target) for tree in worktrees if tree.moves}
    for tree in worktrees:
        # git would hold two records for one path.
        if tree.missing and (tree.outside or (tree.name, tree.path) in targets):
            force = "" if tree.lock is None else "-f -f "
            out.append(
                Refusal(
                    f"the worktree {tree.path} is missing",
                    f"bring it back, or run `git {git_at(tree.home)} worktree remove "
                    f"{force}{shlex.quote(str(tree.path))}`; then {then}",
                    user=True,
                )
            )
        elif tree.outside and tree.branch is None:
            out.append(
                Refusal(
                    f"the worktree {tree.path} is detached, and a branch names its folder",
                    f"run `git -C {shlex.quote(str(tree.path))} switch -c <branch>`; then {then}",
                    user=True,
                )
            )
        elif tree.outside and not tree.moves:
            out.append(
                Refusal(
                    f"the branch {tree.branch} of the worktree {tree.path} takes a folder the layout "
                    "keeps",
                    f"run `git -C {shlex.quote(str(tree.path))} branch -m <type>/<slug>`; then {then}",
                    user=True,
                )
            )
        if tree.missing or not tree.shifts:
            continue
        if tree.lock is not None and not tree.peer:
            out.append(
                Refusal(
                    f"the worktree {tree.path} is locked{f' ({tree.lock})' if tree.lock else ''}",
                    f"run `git {git_at(tree.home)} worktree unlock {shlex.quote(str(tree.path))}`; then {then}",
                )
            )
        gitdir = layout.gitdir_of(tree.path)
        out += [
            Refusal(
                f"the worktree {tree.path} is in the middle of {name}",
                f"finish or abort the {name[2:]}, then {then}",
                user=True,
            )
            for name in (in_progress(gitdir) if gitdir else [])
        ]
    moving = [tree for tree in worktrees if tree.moves]
    groups = {}
    for tree in moving:
        groups.setdefault((tree.name, tree.branch), []).append(tree)
    for (_, branch), group in groups.items():
        if len(group) > 1:
            paths = " and ".join(str(tree.path) for tree in group)
            out.append(
                Refusal(
                    f"the worktrees {paths} hold the one branch {branch}",
                    f"run `git -C <worktree> switch -c <type>/<slug>` for one; then {then}",
                    user=True,
                )
            )
    carried = [move.source for move in moves if move.moves] + [tree.source for tree in worktrees]
    carried += [move.common for move in moves if isinstance(move, Bare)]
    homes = [bare_home(move.common) for move in moves if isinstance(move, Bare)]

    def leaves(path: Path) -> bool:
        return within(path, carried) or any(same_path(path, home) for home in homes)

    # Judging against the earlier worktrees alone refuses a clashing pair once.
    folders = list(standing)
    if root is not None:
        for tree in worktrees:
            if not tree.moves and not tree.missing:
                folder = branch_folder(root, tree.name, tree.source)
                folders += [folder] if folder else []
    for tree in moving:
        out += [
            Refusal(
                f"the worktree {other.path} sits in the worktree {tree.path}, which moves, while it stays",
                f"move it out by hand, then {then}",
                user=True,
            )
            for other in worktrees
            if other is not tree and not other.moves and tree.path in other.path.parents
        ]
        assert root is not None and tree.branch is not None
        found = folder_clash(root, tree.branch, folders, leaves)
        folders.append(tree.branch)
        if found:
            clash, on_disk = found
            rename = f"run `git -C {shlex.quote(str(tree.path))} branch -m <type>/<slug>`"
            out.append(
                Refusal(
                    f"the folder of the branch {tree.branch} of the worktree {tree.path} clashes "
                    f"with {clash}",
                    f"{'move it aside, or ' if on_disk else ''}{rename}; then {then}",
                    user=True,
                )
            )
        holder = next(
            (
                other
                for other in worktrees
                if other is not tree
                and not other.missing
                and (other.source == tree.target or other.source in tree.target.parents)
            ),
            None,
        )
        if holder is not None:
            out.append(
                Refusal(
                    f"{tree.target} lies in the worktree {holder.path}",
                    f"move one by hand, then {then}",
                    user=True,
                )
            )
        elif tree.source not in tree.target.parents and taken(tree.target, moves):
            out.append(Refusal(f"{tree.target} exists", f"move it aside, then {then}", user=True))
        out += [
            refusal
            for refusal in (parked_refusal(tree, then), filesystem_refusal(tree.path, tree, then))
            if refusal
        ]
    present = [tree.path for tree in worktrees if not tree.missing and tree.path.exists()]
    out += stranded_submodules(present, lambda path: final_path(path, moves, worktrees), then)
    return out


def same_path(path: str | Path, other: str | Path) -> bool:
    """Whether path and other name one folder: equal, or both on disk as one,
    as a disk folding case holds two names differing in case."""
    path, other = Path(path), Path(other)
    if path == other:
        return True
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def within(path: str | Path, folders: Iterable[str | Path]) -> bool:
    path = Path(path)
    return any(same_path(held, folder) for held in (path, *path.parents) for folder in folders)


def default_branch(checkout: str | Path) -> str | None:
    head = read_git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", cwd=checkout)
    if head and head.startswith("origin/"):
        return head[len("origin/") :]
    return read_git("symbolic-ref", "-q", "--short", "HEAD", cwd=checkout) or None


def work_branch(checkout: str | Path, default: str | None) -> str | None:
    """The branch checkout holds where it is another than default, origin's default branch;
    None too where checkout lacks origin's ref of default, as under a stale origin/HEAD."""
    held = read_git("symbolic-ref", "-q", "--short", "HEAD", cwd=checkout)
    if held is None or default is None or default == held:
        return None
    return held if has_ref(checkout, f"refs/remotes/origin/{default}") else None


def work_branch_line(
    checkout: str | Path, primary: Path, repo: str | None, default: str | None
) -> str | None:
    """The user's steps that move the work branch of the primary checkout at primary,
    read in checkout, to its own folder; None for no work branch and for one that takes no folder.
    repo: what --repo names, in a workspace of several repos.
    default: origin's default branch."""
    held = work_branch(checkout, default)
    if default is None or held is None or held.split("/")[0].lower() == layout.PRIMARY:
        return None
    add = ["epc", "worktree", "add", held, *(["--repo", repo] if repo else [])]
    return (
        f"{primary} is on {held}, not {default}; the user commits any changes, then runs "
        f"`git -C {shlex.quote(str(primary))} switch {shlex.quote(default)}`, then `{shlex.join(add)}`"
    )


def suggested_base(
    checkout: str | Path, branch: str, others: Iterable[str], placed: Collection[str] = ()
) -> tuple[str, str] | None:
    """(base, start) of the feature branch in the repo of checkout: the default branch,
    or the branch among others whose head is the nearest ancestor of branch's, one of placed,
    already at its place, taken at an equal head; start, the merge base of branch and base.
    None where git reads no default branch."""
    default = default_branch(checkout)
    if default is None or default == branch:
        return None
    ref = (
        default
        if read_git("rev-parse", "-q", "--verify", f"refs/heads/{default}", cwd=checkout)
        else f"origin/{default}"
    )
    count = read_git("rev-list", "--count", f"{ref}..{branch}", cwd=checkout)
    if count is None:
        return None
    best, ref, distance = default, ref, int(count)
    head = read_git("rev-parse", branch, cwd=checkout)
    for other in others:
        if other in (branch, default) or (
            other not in placed and read_git("rev-parse", other, cwd=checkout) == head
        ):
            continue
        if read_git("merge-base", "--is-ancestor", other, branch, cwd=checkout) is None:
            continue
        found = int(read_git("rev-list", "--count", f"{other}..{branch}", cwd=checkout) or distance)
        if found < distance:
            best, ref, distance = other, other, found
    start = read_git("merge-base", branch, ref, cwd=checkout)
    return (best, start) if start else None


def base_lines(worktrees: list[Worktree], linked: list[Worktree]) -> list[str]:
    """The suggested base and start of each feature the worktrees, moving, become,
    with the git config commands setting them; a branch holding a base already takes none.
    linked: every linked worktree of their repos, whose branches are the candidate bases."""
    from . import worktree  # worktree imports this module

    out = []
    for tree in worktrees:
        assert tree.branch is not None
        key = f"branch.{tree.branch}.{worktree.BASE_KEY}"
        if branch_config(tree.home, tree.branch, worktree.BASE_KEY) is not None:
            continue
        others = [
            other.branch
            for other in linked
            if other.name == tree.name
            and other.branch
            and not other.peer
            and layout.TASKS not in Path(other.target).parts
        ]
        placed = [
            other.branch
            for other in linked
            if other.name == tree.name and other.branch and not other.moves
        ]
        found = suggested_base(tree.home, tree.branch, others, placed)
        if found is None:
            continue
        base, start = found
        primary = shlex.quote(str(tree.primary))
        out.append(
            f"the feature {tree.branch} of {tree.name}: base {base}, start {start[:12]}; run "
            f"`git -C {primary} config {shlex.quote(key)} {shlex.quote(base)} && "
            f"git -C {primary} config {shlex.quote(f'branch.{tree.branch}.{worktree.START_KEY}')} {start}`"
        )
    return out


def holders(folder: Path) -> list[tuple[str | None, str | None]]:
    """(pid, command) of each other process whose working directory sits in folder,
    as lsof reports it; none where lsof is missing."""
    try:
        run = subprocess.run(
            ["lsof", "-w", "-b", "-d", "cwd", "-F", "pcn"],
            cwd="/",
            capture_output=True,
            text=True,
            timeout=30,
        )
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


def aside(source: Path) -> Path:
    return source.parent / f".{source.name}.epicycle-move"


def move_one(move: Move, journal: Journal) -> None:
    """Moves the checkout of move to its target, journaled:
    into a folder of its own through a temporary sibling name, else by one rename."""
    if not move.moves:
        return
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


def undone(journal: Journal, error: BaseException) -> Failure | None:
    """Undoes journal after error; the Failure naming what stays changed,
    or where error is an OSError or a Failure, that nothing moved;
    None for an interrupt undone whole."""
    stuck = journal.rollback()
    if stuck:
        return Failure(
            f"cannot move the checkouts ({str(error) or type(error).__name__}), and these stay moved: "
            + "; ".join(stuck)
        )
    if isinstance(error, (OSError, Failure)):
        return Failure(f"cannot move the checkouts, and moved none: {error}")
    return None


def move_checkouts(moves: Iterable[Move], journal: Journal | None = None) -> None:
    """Moves each checkout to its target, journaled in journal.
    Any failure or interrupt undoes the journal; a Failure names each checkout that stays moved."""
    journal = journal or Journal()
    try:
        for move in moves:
            move_one(move, journal)
    except BaseException as error:
        failure = undone(journal, error)
        if failure is None:
            raise
        raise failure from error


def place(moves: list[Move], strays: list[Worktree], linked: dict[str, list[Worktree]]) -> None:
    """Parks each Bare's repo, moves the other primary checkouts of moves and the strays,
    then makes each Bare's primary checkout; repairs each primary's linked worktrees;
    checks each Bare's and that git lists each moved worktree at its place.
    linked: repo name -> its Worktrees.
    One Journal holds it all: any failure or interrupt undoes every step, the repairs included;
    interrupting holds a signal to the next step.
    Last, deletes what each Bare parked."""
    journal = Journal()
    bares = [move for move in moves if isinstance(move, Bare)]
    with interrupting():
        try:
            for move in moves:
                present = [
                    tree.path
                    for tree in linked.get(move.name, [])
                    if not tree.missing and tree.path.exists()
                ]
                if present:
                    home = move.common if isinstance(move, Bare) else move.source
                    journal.step(
                        lambda home=home, present=present: repair(home, present),
                        f"the linked worktrees of {home} need a repair: run `git {git_at(home)} worktree repair`",
                    )
            for move in bares:
                move.park_repo(journal)
            for move in moves:
                if move not in bares:
                    move_one(move, journal)
            for tree in strays:
                move_one(tree, journal)
            for move in bares:
                move.place(journal)
            for move in moves:
                repair(
                    move.target,
                    [tree.target for tree in linked.get(move.name, []) if tree.target.exists()],
                )
            for move in bares:
                move.check()
            problems = [
                problem
                for move in moves
                for problem in misplaced(move.target, linked.get(move.name, []))
            ]
            if problems:
                raise Failure("; ".join(problems))
            raise_caught()
        except BaseException as error:
            failure = undone(journal, error)
            if failure is None:
                raise
            raise failure from error
    for move in bares:
        move.finish()


# Signals caught while interrupts are held, raised as KeyboardInterrupt at the next journal step
# or when the outermost hold ends; HOLDING counts the holds.
CAUGHT, HOLDING = [], [0]


@contextlib.contextmanager
def interrupting() -> Generator[None]:
    """Records SIGINT, SIGTERM and SIGHUP while it holds, so a running git finishes its write;
    the next journal step raises KeyboardInterrupt for them, and the journal rolls back;
    one held as the outermost ends, past every step, it raises there.
    Outside the main thread it changes nothing."""
    names = [name for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
    try:
        held = {
            name: signal.signal(getattr(signal, name), lambda signum, frame: CAUGHT.append(signum))
            for name in names
        }
    except ValueError:
        held = {}
    HOLDING[0] += 1
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        HOLDING[0] -= 1
        for name, handler in held.items():
            signal.signal(getattr(signal, name), handler)
        if not HOLDING[0] and failed:
            CAUGHT.clear()
    if not HOLDING[0]:
        raise_caught()


def raise_caught() -> None:
    if CAUGHT:
        CAUGHT.clear()
        raise KeyboardInterrupt


def repair(primary: str | Path, paths: Iterable[str | Path]) -> None:
    run = subprocess.run(
        ["git", *config.bare_args(primary), "worktree", "repair", *map(str, paths)],
        cwd=primary,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    for line in run.stderr.strip().splitlines() if run.returncode != 0 else []:
        print(f"epc: warning: git worktree repair: {line}", file=sys.stderr)


def misplaced(primary: Path, worktrees: Iterable[Worktree]) -> list[str]:
    listed = {found.path.resolve(): found for found in worktree_list(primary)}
    out = []
    for tree in worktrees:
        if tree.missing or not tree.shifts:
            continue
        found = listed.get(tree.target.resolve())
        if found is None or found.prunable:
            out.append(
                f"git lists the worktree {tree.target} {'as prunable' if found else 'elsewhere'}; run "
                f"`git -C {shlex.quote(str(primary))} worktree repair {shlex.quote(str(tree.target))}`"
            )
    return out


def drop_folder(folder: Path) -> bool:
    """Whether folder is gone: absent, or removed as empty.
    On macOS a folder that holds only Finder's .DS_Store counts as empty."""
    if folder.is_symlink():
        return False
    try:
        held = list(folder.iterdir())
        if sys.platform == "darwin" and [entry.name for entry in held] == [".DS_Store"]:
            held[0].unlink()
        folder.rmdir()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def remove_emptied(root: Path, worktrees: Iterable[Move], keep: Iterable[Path]) -> None:
    stops = {root, *root.parents, *keep}
    for tree in worktrees:
        folder = tree.source.parent
        while folder not in stops and folder.is_dir() and drop_folder(folder):
            print(f"epc: removed {folder}, which the moves emptied")
            folder = folder.parent


def moved_path(path: Path, moves: Iterable[Move]) -> Path:
    for move in moves:
        if move.moves and (path == move.source or move.source in path.parents):
            return move.target / path.relative_to(move.source)
    return path


# What the workspace root leaves unloaded of a repo's own agent setup, which stays in its checkout.
REPO_ONLY = ".claude/, .mcp.json, CLAUDE.md"


def stage_version(
    root: Path, version: str, commit: str | None, releases: launcher.Releases | None
) -> Path:
    """A temporary folder beside root holding the version folder of the pin (version, commit),
    which proves the pin runs before anything moves."""
    stage = None
    try:
        beside = next(folder for folder in root.parents if folder.is_dir())
        stage = Path(tempfile.mkdtemp(dir=beside, prefix=f".{root.name}.epicycle-"))
        launcher.version_folder(stage / version, version, commit, releases)
    except BaseException as error:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if isinstance(error, OSError):
            raise Failure(
                f"cannot place the version folder of {version} beside {root}, and moved nothing: "
                f"{error}"
            ) from error
        raise
    return stage


def joined(
    specs: list[Spec], directory: str | Path | None, cwd: Path
) -> tuple[Path | None, layout.Workspace | None, list[Move], list[Refusal]]:
    """(the workspace root or None where none is known, the workspace it holds or None,
    a Move per checkout, the Refusals found)
    of the checkouts of specs joining one workspace at directory.
    directory defaults to the folder each sits in."""
    refusals, found = (
        [],
        [],
    )  # found: (Spec, its checkout's root or its bare repo's home, the bare repo or None)
    for item in specs:
        target = (cwd / item.value).resolve()
        top = layout.checkout_root(target) if target.exists() else None
        common = bare_common(top, target) if target.exists() else None
        if common is not None:
            found.append((item, bare_home(common), common))
        elif top is None:
            refusals.append(Refusal(f"{target} is no git checkout", "name a checkout's folder"))
        elif not is_primary(top):
            refusals.append(no_primary(top))
        else:
            found.append((item, top, None))
    if directory is None:
        parents = sorted({top.parent for _, top, _ in found})
        if len(parents) > 1:
            refusals.append(
                Refusal(
                    f"the checkouts sit in {', '.join(map(str, parents))}",
                    "name the workspace's folder: --dir <dir>",
                    user=True,
                )
            )
        if len(parents) != 1:
            return None, None, [], refusals
        root = parents[0]
    else:
        root = (cwd / directory).resolve()
    held = layout.find_workspace(root)
    workspace = config.load_workspace(root) if held == root else None
    if held and held != root:
        refusals.append(
            Refusal(
                f"{root} sits in the workspace {held}",
                f"pass --dir {shlex.quote(str(held))} to join the workspace",
            )
        )
    elif held is None and layout.checkout_root(root):
        refusals.append(
            Refusal(
                f"{root} sits in the checkout {layout.checkout_root(root)}",
                f"pick a --dir outside {layout.checkout_root(root)}",
            )
        )
    elif root.exists() and not root.is_dir():
        refusals.append(Refusal(f"{root} exists and is no folder"))
    moves, targets = [], {}
    for item, top, common in found:
        try:
            name = item.name or repo_name(origin_of(common or top))
        except Failure as error:
            refusals.append(failure_refusal(error))
            continue
        target = root / layout.PRIMARY / name
        if workspace and name in workspace.repos:
            if top == layout.path(workspace, name).resolve():
                moves.append(Move(name, top, top))
            else:
                refusals.append(
                    Refusal(
                        f"the workspace {root} holds {name}",
                        f"name the checkout: <name>={top}",
                        user=True,
                    )
                )
            continue
        inside = layout.find_workspace(top)
        if inside:
            refusals.append(
                Refusal(
                    f"{top} sits in the workspace {inside}", f"name a checkout outside {inside}"
                )
            )
            continue
        if target in targets:
            refusals.append(
                Refusal(
                    f"{targets[target]} and {top} each go to {target}",
                    "name one: <name>=<path>",
                    user=True,
                )
            )
            continue
        targets[target] = top
        if common is None:
            moves.append(Move(name, top, target))
            continue
        move, reasons = bare_move(name, common, target, "convert")
        moves.append(move)
        refusals += reasons
    main = root / layout.PRIMARY
    plain = main.is_dir() and not main.is_symlink() and not (main / ".git").exists()
    if (
        workspace is None
        and (main.exists() or main.is_symlink())
        and not plain
        and main not in {move.source for move in moves}
    ):
        fix = (
            f"move it aside, or run `epc convert <path>... {main}`"
            if (main / ".git").exists()
            else "move it aside, then convert"
        )
        refusals.append(
            Refusal(
                f"{main} exists, where the workspace holds its primary checkouts", fix, user=True
            )
        )
    return root, workspace, first_into_main(moves, main), refusals


# The fetch refspec of origin a bare clone lacks.
REFSPEC = "+refs/heads/*:refs/remotes/origin/*"


def bare_git(common: Path, *args: str) -> str | None:
    return read_git(*args, cwd=common)


class Bare(Move):
    """The primary checkout a bare repo becomes at target:
    the linked worktree on its default branch folds into it, else git fills a fresh one.

    common   the bare repo
    pointer  the .git file of the folder the repo stands for, naming it; None for none
    branch   the default branch, the primary checkout's
    fold     the Listed of the linked worktree that folds; None for a fresh primary
    admin    the fold's admin dir in common
    fetch    origin lacks a fetch refspec
    offline  the fetch of origin failed
    source   the fold's worktree; else common
    """

    def __init__(self, name: str, common: Path, target: Path) -> None:
        super().__init__(name, common, target)
        self.common, self.branch, self.fold, self.admin = common, None, None, None
        home = bare_home(common)
        self.pointer = home / ".git" if home != common and (home / ".git").is_file() else None
        self.refspecs = (
            bare_git(common, "config", "--get-all", "remote.origin.fetch") or ""
        ).splitlines()
        self.fetch, self.offline = not self.refspecs, False
        self.parked = []  # what place parks, deleted by finish

    @property
    def fresh(self) -> bool:
        return self.fold is None

    def tree_file(self, path: str) -> str | None:
        return (
            bare_git(self.common, "show", f"refs/heads/{self.branch}:{path}")
            if self.branch
            else None
        )

    def tree_pin(self) -> tuple[str | None, ...]:
        try:
            data = json.loads(self.tree_file(CONFIG) or "{}")
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        return tuple(
            value if isinstance(value, str) and value else None
            for value in (data.get("version"), data.get("commit"))
        )

    def parks(self) -> list[Path]:
        out = [aside(self.common), *([aside(self.pointer)] if self.pointer else [])]
        out.append(aside(self.common / "index"))
        if self.fold and self.admin is not None:
            out += [aside(self.source / ".git"), folded(self.common, self.admin.name)]
        return out

    def lines(self) -> list[str]:
        out = [
            f"fold the linked worktree {self.fold.path} into the primary checkout {self.target}, its .git the bare "
            f"repo {self.common}"
            if self.fold
            else f"move the bare repo {self.common} to {self.target / '.git'} and check out {self.branch} in "
            f"{self.target}, the primary checkout"
        ]
        if self.fold and bare_git(self.common, "rev-parse", "--show-ref-format") == "reftable":
            out.append(
                f"drop the HEAD reflog of {self.source}, which the reftable format keeps in the worktree's "
                "own tables"
            )
        out += [f"remove {self.pointer}, which names the bare repo"] if self.pointer else []
        out += (
            [
                f"set origin's fetch refspec {REFSPEC} in {self.target}, fetch origin and set origin/HEAD"
            ]
            if self.fetch
            else []
        )
        out += (
            [
                f"set the upstream of {self.branch} in {self.target} to origin/{self.branch}, unless origin lacks "
                f"{self.branch}"
            ]
            if self.untracked()
            else []
        )
        return out

    def park_repo(self, journal: Journal) -> None:
        self.mode = self.common.stat().st_mode & 0o7777
        journal.rename(self.common, aside(self.common))
        if self.pointer is not None:
            self.park(journal, self.pointer)

    def place(self, journal: Journal) -> None:
        """Makes the primary checkout from the parked repo, each step journaled:
        the fold moves to its place, the repo to its .git,
        the fold's index and HEAD reflog become the repo's,
        core.bare goes false and HEAD names the default branch;
        a fresh primary takes its files from git reset --hard.
        What place parks, finish deletes."""
        primary, gitdir = self.target, self.target / ".git"
        if self.fold:
            move_one(Move(self.name, self.source, primary), journal)
            self.park(journal, primary / ".git")
        else:
            journal.makedirs(primary)
        if self.common in gitdir.parents:
            self.common.chmod(self.mode)
        journal.rename(aside(self.common), gitdir)
        index = gitdir / "index"
        if index.exists():
            self.park(journal, index)
        admin = gitdir / self.admin.relative_to(self.common) if self.fold and self.admin else None
        if admin is not None and (admin / "index").is_file():
            journal.rename(admin / "index", index)
        for file in (gitdir / "config", gitdir / "config.worktree"):
            value = (
                read_git("config", "--file", str(file), "--get", "core.bare", cwd=primary)
                if file.is_file()
                else None
            )
            if value is not None:
                journal.step(
                    lambda file=file, value=value: git(
                        "config", "--file", str(file), "core.bare", value, cwd=primary
                    ),
                    f"{file} sets core.bare false",
                )
                git("config", "--file", str(file), "core.bare", "false", cwd=primary)
        self.point_head(journal, gitdir)
        if admin is not None:
            self.take_reflog(journal, admin / "logs" / "HEAD", gitdir / "logs" / "HEAD")
            journal.rename(admin, folded(gitdir, admin.name))
            self.parked.append(folded(gitdir, admin.name))
            return
        orig = read_git("rev-parse", "-q", "--verify", "ORIG_HEAD", cwd=primary)
        journal.step(
            lambda: clear_tree(primary, orig), f"{primary} holds the files git reset --hard wrote"
        )
        git("-c", "core.logAllRefUpdates=false", "reset", "-q", "--hard", cwd=primary)

    def park(self, journal: Journal, path: Path) -> None:
        self.parked.append(aside(path))
        journal.rename(path, aside(path))

    def take_reflog(self, journal: Journal, logs: Path, held: Path) -> None:
        """Appends the fold's HEAD reflog, logs, to the repo's, held, journaled;
        the reftable format keeps its reflogs in its tables, and there the fold's goes."""
        if not logs.is_file():
            return
        journal.makedirs(held.parent)
        size = held.stat().st_size if held.is_file() else None
        journal.step(lambda: cut(held, size), f"{held} holds the HEAD reflog of {self.source}")
        with open(held, "ab") as out:
            out.write(logs.read_bytes())

    def point_head(self, journal: Journal, gitdir: Path) -> None:
        head = f"refs/heads/{self.branch}"
        held = read_git(f"--git-dir={gitdir}", "symbolic-ref", "-q", "HEAD", cwd=self.target)
        if held == head:
            return
        if held is not None:
            back = ("symbolic-ref", "HEAD", held)
        else:
            back = (
                "update-ref",
                "--no-deref",
                "HEAD",
                git(f"--git-dir={gitdir}", "rev-parse", "HEAD", cwd=self.target),
            )
        journal.step(
            lambda: git(f"--git-dir={gitdir}", *back, cwd=self.target),
            f"HEAD of {gitdir} names {head}",
        )
        git(f"--git-dir={gitdir}", "symbolic-ref", "HEAD", head, cwd=self.target)

    def check(self) -> None:
        bare = read_git("rev-parse", "--is-bare-repository", cwd=self.target)
        if bare != "false":
            raise Failure(f"git reads {self.target} as {'a bare repo' if bare else 'no repo'}")
        git("status", "--porcelain", cwd=self.target)

    def finish(self) -> None:
        for path in self.parked:
            try:
                shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
            except OSError as error:
                print(f"epc: warning: cannot remove {path}: {error}", file=sys.stderr)

    def untracked(self) -> bool:
        return (
            bool(self.branch)
            and bare_git(self.common, "config", "--get", f"branch.{self.branch}.merge") is None
        )

    def hand_steps(self) -> list[str]:
        target = shlex.quote(str(self.target))
        out = (
            [
                f"git -C {target} config remote.origin.fetch '{REFSPEC}'",
                f"git -C {target} fetch origin",
                f"git -C {target} remote set-head origin -a",
            ]
            if self.fetch
            else []
        )
        out += (
            [
                f"git -C {target} config branch.{self.branch}.remote origin",
                f"git -C {target} config branch.{self.branch}.merge refs/heads/{self.branch}",
            ]
            if self.untracked()
            else []
        )
        return out

    def track(self) -> None:
        """Sets the default branch's upstream to origin's branch of its name,
        where it has none and origin holds one or the fetch of origin failed; else warns.
        The config needs no remote-tracking ref."""
        if read_git("config", "--get", f"branch.{self.branch}.merge", cwd=self.target) is not None:
            return
        ref_decides = (
            not self.offline
            or read_git("config", "--get", "remote.origin.url", cwd=self.target) is None
        )
        if (
            ref_decides
            and read_git(
                "rev-parse", "-q", "--verify", f"refs/remotes/origin/{self.branch}", cwd=self.target
            )
            is None
        ):
            print(
                f"epc: warning: origin holds no {self.branch}; epc sync fast-forwards {self.target} once its "
                f"branch tracks one: run `git -C {shlex.quote(str(self.target))} branch --set-upstream-to <remote branch>`",
                file=sys.stderr,
            )
            return
        git("config", f"branch.{self.branch}.remote", "origin", cwd=self.target)
        git("config", f"branch.{self.branch}.merge", f"refs/heads/{self.branch}", cwd=self.target)

    def fetch_origin(self) -> None:
        git("config", "remote.origin.fetch", REFSPEC, cwd=self.target)
        try:
            git("fetch", "-q", "origin", cwd=self.target)
            git("remote", "set-head", "origin", "-a", cwd=self.target)
        except Failure as error:
            self.offline = True
            print(f"epc: warning: {error}; epc sync fetches origin", file=sys.stderr)


def folded(gitdir: Path, name: str) -> Path:
    return gitdir / f".{name}.epicycle-fold"


def cut(path: Path, size: int | None) -> None:
    if size is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
    else:
        os.truncate(path, size)


def clear_tree(primary: Path, orig: str | None) -> None:
    """Undoes git reset --hard in the fresh primary checkout at primary:
    deletes all it holds but its .git, the index, and ORIG_HEAD, or points it back at orig."""
    for path in primary.iterdir():
        if path.name == ".git":
            continue
        shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    with contextlib.suppress(FileNotFoundError):
        (primary / ".git" / "index").unlink()
    if orig is None:
        read_git("update-ref", "-d", "ORIG_HEAD", cwd=primary)
    else:
        git("update-ref", "--no-deref", "ORIG_HEAD", orig, cwd=primary)


def listed_branch(found: Listed) -> str | None:
    gitdir = layout.gitdir_of(found.path) if found.branch is None and found.path.exists() else None
    return found.branch or (operation_branch(gitdir) if gitdir else None)


def bare_move(name: str, common: Path, target: Path, then: str) -> tuple[Bare, list[Refusal]]:
    """(the Bare making a primary checkout of the repo name at target from the bare repo common,
    its Refusals)."""
    move = Bare(name, common, target)
    if bare_git(common, "config", "--type=bool", "--get", "remote.origin.mirror") == "true":
        return move, [
            Refusal(
                f"{common} is a mirror clone, whose fetch overwrites its local branches",
                f"clone a checkout of its origin, then {then} that",
            )
        ]
    out = [
        Refusal(
            f"{common} fetches origin into its local branches ({refspec}), so a fetch overwrites the local branches",
            f"run `git --git-dir={shlex.quote(str(common))} config --replace-all remote.origin.fetch "
            f"'{REFSPEC}'`; then {then}",
        )
        for refspec in move.refspecs
        if writes_branches(refspec)
    ]
    if bare_git(common, "config", "--get", "core.worktree") is not None:
        out.append(
            Refusal(
                f"{common} sets core.worktree",
                f"run `git --git-dir={shlex.quote(str(common))} config --unset "
                f"core.worktree`; then {then}",
            )
        )
    try:
        listed = worktree_list(common)
    except Failure as error:
        return move, out + [Refusal(str(error))]
    out += [
        Refusal(
            f"the worktree {found.path} sits in the bare repo {common}",
            f"run `git --git-dir={shlex.quote(str(common))} worktree move {shlex.quote(str(found.path))} <path>`; then {then}",
            user=True,
        )
        for found in listed
        if common in found.path.parents
    ]
    origin_head = bare_git(common, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    branch = (
        origin_head[len("origin/") :]
        if origin_head and origin_head.startswith("origin/")
        else bare_git(common, "symbolic-ref", "-q", "--short", "HEAD")
    )
    if branch is None:
        return move, out + [
            Refusal(
                f"the default branch of {common} is unknown: its HEAD is detached",
                f"run `git --git-dir={shlex.quote(str(common))} symbolic-ref HEAD "
                f"refs/heads/<default branch>`; then {then}",
                user=True,
            )
        ]
    move.branch = branch
    if bare_git(common, "rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}") is None:
        return move, out + [
            Refusal(
                f"the default branch {branch} of {common} has no commits",
                f"run `git --git-dir={shlex.quote(str(common))} branch {branch} <commit>`; then {then}",
                user=True,
            )
        ]
    fold = next((found for found in listed if listed_branch(found) == branch), None)
    if fold is not None:
        move.fold, move.admin = fold, layout.gitdir_of(fold.path)
        # A missing one is refused below; the later reads take the bare repo in its place.
        if move.admin is not None:
            move.source = fold.path
        out += fold_refusals(move, then)
    out += [
        Refusal(f"{parked} exists", f"move it aside, then {then}", user=True)
        for parked in move.parks()
        if os.path.lexists(parked)
    ]
    if fold is None:
        return move, out
    refusal = filesystem_refusal(common, Move(name, common, target / ".git"), then)
    return move, out + ([refusal] if refusal else [])


def writes_branches(refspec: str) -> bool:
    """Whether the fetch refspec refspec can write a ref under refs/heads/: its destination one,
    or a pattern whose text before * opens refs/heads/ or is part of it."""
    if refspec.startswith("^"):
        return False
    destination = refspec.partition(":")[2]
    head, star, _ = destination.partition("*")
    return head.startswith("refs/heads/") or bool(star) and "refs/heads/".startswith(head)


def fold_refusals(move: Bare, then: str) -> list[Refusal]:
    """Each Refusal of the fold of move: a worktree missing, locked, or holding per-worktree config,
    sparse-checkout, submodules, per-worktree refs,
    a split index or any admin dir entry outside INERT;
    the primary checkout's own refusals name an operation in progress."""
    assert move.fold is not None
    tree, admin, common = move.fold.path, move.admin, move.common
    reasons = []  # (what, its fix)
    if admin is None:
        force = "" if move.fold.lock is None else "-f -f "
        reasons.append(
            (
                "is missing",
                f"bring it back, or run `git --git-dir={shlex.quote(str(common))} worktree remove "
                f"{force}{shlex.quote(str(tree))}`",
            )
        )
    else:
        if move.fold.lock is not None:
            lock = f" ({move.fold.lock})" if move.fold.lock else ""
            reasons.append(
                (
                    f"is locked{lock}",
                    f"run `git --git-dir={shlex.quote(str(common))} worktree unlock {shlex.quote(str(tree))}`",
                )
            )
        settings = admin / "config.worktree"
        if settings.is_file() and read_git("config", "--file", str(settings), "--list", cwd=tree):
            reasons.append(
                (
                    f"holds per-worktree config in {settings}",
                    f"move its settings to {common / 'config'} and empty {settings}",
                )
            )
        sparse = admin / "info" / "sparse-checkout"
        if sparse.exists():
            reasons.append(
                (
                    f"holds sparse-checkout patterns in {sparse}",
                    f"run `git -C {shlex.quote(str(tree))} sparse-checkout disable`, then delete {sparse}",
                )
            )
        if (admin / "modules").exists():
            reasons.append(
                (
                    f"holds submodules in {admin / 'modules'}",
                    f"run `git -C {shlex.quote(str(tree))} submodule deinit --all`, then delete {admin / 'modules'}",
                )
            )
        refs = read_git(
            "for-each-ref",
            "--format=%(refname)",
            "refs/worktree/",
            "refs/bisect/",
            "refs/rewritten/",
            cwd=tree,
        )
        if refs:
            reasons.append(
                (
                    f"holds the per-worktree refs {', '.join(refs.splitlines())}",
                    f"end the operation holding them, or run `git -C {shlex.quote(str(tree))} update-ref -d <ref>`",
                )
            )
        if read_git("rev-parse", "--shared-index-path", cwd=tree):
            reasons.append(
                (
                    "holds a split index",
                    f"run `git -C {shlex.quote(str(tree))} update-index --no-split-index`",
                )
            )
        if not in_progress(admin):
            reasons += [
                (f"holds {found}, which the fold cannot carry", fix)
                for found, fix in unknown_entries(tree, admin)
                if not (refs and admin / "refs" in found.parents)
            ]
    switch = f"; or run `git -C {shlex.quote(str(tree))} switch -c <branch>`" if admin else ""
    return [
        Refusal(
            f"the worktree {tree} holds the default branch {move.branch} and cannot fold into the primary "
            f"checkout: it {what}",
            f"{fix}{switch}; then {then}",
            user=True,
        )
        for what, fix in reasons
    ]


# What a fold's admin dir may hold: git's per-worktree state the primary checkout takes or drops.
INERT = {
    "HEAD",
    "ORIG_HEAD",
    "FETCH_HEAD",
    "AUTO_MERGE",
    "COMMIT_EDITMSG",
    "index",
    "logs",
    "commondir",
    "gitdir",
    "reftable",
    "config.worktree",
    "locked",
    "modules",
}


def unknown_entries(tree: Path, admin: Path) -> list[tuple[Path, str]]:
    """(path, its fix) of each entry of admin, the admin dir of the worktree at tree,
    outside INERT and the files fold_refusals names: a refs folder holding refs,
    info beside sparse-checkout, a sequence's sequencer, a message a commit takes,
    the shared index files of an index git reads whole."""
    out = []
    for entry in sorted(admin.iterdir()):
        name = entry.name
        if name in INERT or name.startswith("sharedindex."):
            continue
        if name == "sequencer":
            out.append(
                (
                    entry,
                    f"run `git -C {shlex.quote(str(tree))} cherry-pick --continue`, or `git -C {shlex.quote(str(tree))} "
                    "cherry-pick --quit`",
                )
            )
        elif name in ("MERGE_MSG", "SQUASH_MSG"):
            out.append((entry, f"run `git -C {shlex.quote(str(tree))} commit`, or delete {entry}"))
        elif name == "refs" and (admin / "reftable").is_dir():
            continue  # the reftable format's stub, its refs in reftable
        elif name in ("refs", "info"):
            out += [
                (found, f"delete {found}")
                for found in sorted(entry.rglob("*"))
                if not found.is_dir() and found != admin / "info" / "sparse-checkout"
            ]
        else:
            out.append((entry, f"finish the operation writing {entry}, or delete {entry}"))
    return out


class Plan:
    """What a convert does, built before anything changes.

    root       the workspace root; None where the checkouts name none
    workspace  the workspace already at root the checkouts join; None for a new one
    moves      a Move per primary checkout, a checkout the workspace already lists staying
    new        the moves of the checkouts the config lists anew
    linked     repo name -> a Worktree per linked worktree of its primary checkout
    strays     the Worktrees that move to their places in the layout
    unplaced   linked worktrees sit outside the layout, and the run moves none
    remotes    repo name -> its remotes, of each new checkout
    refusals   each Refusal standing
    bases      the suggested base of each feature a stray becomes
    peers      branch -> the repos whose peers the feature folder a stray fills takes
    updates    what the user updates by hand after the moves
    pinned     the local_pin of a new workspace
    relay      the folder is the workspace already
    """

    def __init__(
        self,
        root: Path | None,
        workspace: layout.Workspace | None,
        moves: list[Move],
        refusals: Iterable[Refusal],
        worktrees: bool = False,
        rerun: str = "epc convert --worktrees",
        relay: bool = False,
    ) -> None:
        self.root, self.workspace, self.moves, self.refusals = (
            root,
            workspace,
            moves,
            list(refusals),
        )
        self.relay = relay
        held = workspace.repos if workspace else {}
        self.new = [move for move in moves if move.name not in held]
        self.refusals += move_refusals(self.new, "convert")
        self.refusals += [
            reason for move in self.new for reason in placement_refusals(move, self.new)
        ]
        if (
            workspace is None
            and root
            and moves
            and all(move.source != root for move in moves)
            and (root / CONFIG).is_file()
            and layout.workspace_repos(root) is None
        ):
            self.refusals.append(
                Refusal(
                    f"{root / CONFIG} holds no repos",
                    "move it aside, then convert",
                    user=True,
                )
            )
        self.remotes = {}
        for move in self.new:
            try:
                self.remotes[move.name] = remotes_of(move.source)
            except Failure as error:
                self.refusals.append(failure_refusal(error))
        repos = {name: {"remotes": remotes} for name, remotes in self.remotes.items()}
        repos.update({name: entry for name, entry in held.items()})
        self.refusals += [
            Refusal(problem) for problem in config.workspace_problems({"repos": repos})
        ]
        self.linked = self.place_worktrees(root) if root is not None else {}
        trees = [tree for listed in self.linked.values() for tree in listed]
        self.strays = inner_first(tree for tree in trees if tree.moves)
        standing = [
            found.folder
            for found in (layout.checkouts(workspace) if workspace else ())
            if found.folder is not None and found.repo not in self.linked
        ]
        self.refusals += worktree_refusals(root, trees, self.moves, "convert", standing)
        outside = [tree for tree in trees if tree.outside]
        bares = [move for move in moves if isinstance(move, Bare)]
        for move in bares:
            if not move.fresh:
                self.refusals += [
                    Refusal(
                        f"the worktree {move.source}, which folds into {move.target}, sits in the "
                        f"checkout {other.source}, which moves",
                        f"move one by hand, then run `{rerun}`",
                        user=True,
                    )
                    for other in moves
                    if other is not move
                    and other.moves
                    and not (isinstance(other, Bare) and other.fresh)
                    and other.source in move.source.parents
                ]
            for tree in trees:
                if not tree.moves and (
                    tree.source == move.target or tree.source in move.target.parents
                ):
                    self.refusals.append(
                        Refusal(
                            f"the worktree {tree.path} holds {move.target}, the primary checkout "
                            f"of {move.name}, and stays",
                            f"move it out by hand, then run `{rerun}`",
                            user=True,
                        )
                    )
                if move.fresh or not tree.moves:
                    continue
                if move.source in tree.target.parents:
                    self.refusals.append(
                        Refusal(
                            f"{tree.target} lies in the worktree {move.source}, which folds into "
                            f"{move.target}",
                            f"move one by hand, then run `{rerun}`",
                            user=True,
                        )
                    )
                if tree.path in move.source.parents:
                    self.refusals.append(
                        Refusal(
                            f"the worktree {move.source}, which folds into {move.target}, sits in "
                            f"the worktree {tree.path}, which moves",
                            f"move one by hand, then run `{rerun}`",
                            user=True,
                        )
                    )
        self.unplaced = bool(outside or bares) and not worktrees
        if self.unplaced and outside:
            self.refusals.append(
                Refusal(
                    f"the linked worktrees {', '.join(str(tree.path) for tree in outside)} sit "
                    "outside the layout; --worktrees moves them as the plan shows",
                    f"review the plan, then run `{rerun}`",
                )
            )
        if self.unplaced:
            self.refusals += [
                Refusal(
                    f"{move.common} is a bare repo; --worktrees makes it the primary checkout "
                    f"{move.target} as the plan shows",
                    f"review the plan, then run `{rerun}`",
                )
                for move in bares
            ]
        self.bases = base_lines(self.strays, trees)
        self.peers = self.folder_peers()
        fresh = [move for move in moves if isinstance(move, Bare) and move.fresh]
        self.pinned = (
            None
            if workspace
            else local_pin(
                [move.source for move in moves if move not in fresh],
                [move.tree_pin() for move in fresh],
            )
        )
        self.updates = self.hand_updates()
        self.refusals = list({str(refusal): refusal for refusal in self.refusals}.values())

    def place_worktrees(self, root: Path) -> dict[str, list[Worktree]]:
        held = self.workspace.repos if self.workspace else {}
        names = set(held) | {move.name for move in self.moves}
        out = {}
        for move in self.moves:
            try:
                listed = worktree_list(move.source)
            except Failure as error:
                self.refusals.append(Refusal(str(error)))
                continue
            stale = (
                {
                    recorded: place
                    for place, recorded in layout.moved_worktrees(self.workspace, move.name)
                }
                if self.workspace and move.name in held
                else {}
            )
            out[move.name] = place_worktrees(root, names, move, listed, stale)
        return out

    def folder_peers(self) -> dict[str, list[str]]:
        """Branch -> the repos whose peers the feature folder each stray fills takes:
        every repo of the workspace, or those the branch's epicyclePeers names,
        less those the folder holds."""
        from . import worktree  # worktree imports this module

        names = list(
            dict.fromkeys(
                [*(self.workspace.repos if self.workspace else ()), *(m.name for m in self.moves)]
            )
        )
        out = {}
        for tree in self.strays:
            assert tree.branch is not None
            if tree.branch in out:
                continue
            key = f"branch.{tree.branch}.{worktree.PEERS_KEY}"
            choice = next(
                (
                    value
                    for value in (
                        read_git("config", "--get", key, cwd=move.source) for move in self.moves
                    )
                    if value is not None
                ),
                None,
            )
            wanted = (
                names
                if choice is None
                else []
                if choice == worktree.NO_PEERS
                else [name for name in choice.split(",") if name in names]
            )
            filled = {other.name for other in self.strays if other.branch == tree.branch}
            folder = tree.target.parent
            out[tree.branch] = [
                name
                for name in wanted
                if name not in filled
                and not ((folder / name).exists() or (folder / name).is_symlink())
            ]
        return {branch: repos for branch, repos in out.items() if repos}

    def hand_updates(self) -> list[str]:
        moving = [move for move in self.new if move.moves]
        out = []
        if moving or self.strays:
            out.append("update paths to the old checkouts in scripts, aliases and editor settings")
        several = (
            len({*(self.workspace.repos if self.workspace else ()), *(m.name for m in self.moves)})
            > 1
        )
        from . import sync  # sync imports this module

        for move in self.moves:
            # A bare repo's primary checkout is made on the default branch.
            if not isinstance(move, Bare):
                line = work_branch_line(
                    move.source,
                    move.target,
                    move.name if several else None,
                    sync.origin_default(move.source),
                )
                out += [line] if line else []
        for move in moving:
            for name, url, named in relative_remotes(move.source, self.remotes.get(move.name, {})):
                out.append(
                    f"the remote {name} of {move.name} names {url}, relative to {move.source}; run "
                    f"`git -C {shlex.quote(str(move.target))} remote set-url {name} "
                    f"{shlex.quote(str(named))}`"
                )
        if not moving:
            return out
        out.append(
            f"each repo's own agent settings ({REPO_ONLY}) load only in sessions opened in that repo; move "
            f"what the workspace needs to {self.root}"
        )
        return out

    def lines(self, refusals: bool = True) -> list[str]:
        out = [
            f"{self.root} is already the workspace; convert lays it out again"
            if self.relay
            else f"the checkouts join the workspace {self.root}"
            if self.workspace
            else f"{self.root} becomes the workspace"
            if self.root
            else "the workspace's folder is unknown"
        ]
        for move in self.moves:
            if isinstance(move, Bare):
                out += move.lines()
            elif not self.relay:
                out.append(
                    f"move {move.source} to {move.target}"
                    if move.moves
                    else f"keep {move.source} where it is"
                )
            out += [
                f"move the linked worktree {tree.path} to {tree.target}"
                for tree in self.linked.get(move.name, [])
                if tree.moves
            ]
        if self.remotes:
            assert self.root
            out.append(f"list {', '.join(self.remotes)} in {self.root / CONFIG}")
        if self.workspace is None:
            version = self.pinned[0] if self.pinned else "the newest release"
            out.append(f"pin the workspace at {version}")
        for branch, repos in self.peers.items():
            assert self.root
            folder = layout.folder(layout.Workspace(self.root, {}), branch)
            out += [
                f"add a peer of {repo} at {folder / repo}, at its origin's default branch"
                for repo in repos
            ]
        out += self.bases + self.updates
        return out + ([f"refused: {refusal}" for refusal in self.refusals] if refusals else [])

    def move(
        self,
        root: Path,
        version: str | None,
        commit: str | None,
        releases: launcher.Releases | None,
    ) -> None:
        """Places the version folder of the pin (version, commit) of a new workspace at root,
        and moves the checkouts and the worktrees, as place does;
        a signal while place holds rolls back,
        and one after raises KeyboardInterrupt as the moves end."""
        with interrupting():
            stage = (
                stage_version(root, version, commit, releases)
                if self.workspace is None and version
                else None
            )
            try:
                leaving = [(move.source, move.target) for move in self.new if move.moves]
                leaving += [(tree.path, tree.target) for tree in self.strays if tree.path.exists()]
                for source, target in leaving:
                    for pid, command in holders(source):
                        print(
                            f"epc: warning: process {pid} ({command}) works in {source}; it follows the checkout "
                            f"to {target}",
                            file=sys.stderr,
                        )
                place(self.moves, self.strays, self.linked)
                self.placed = True
                if stage is not None and version:
                    placed = root / layout.VERSIONS / version
                    if not placed.exists():
                        placed.parent.mkdir(exist_ok=True)
                        os.rename(stage / version, placed)
            finally:
                if stage is not None:
                    shutil.rmtree(stage, ignore_errors=True)

    def run(self, releases: launcher.Releases | None) -> int:
        root = self.root
        assert root
        version, commit = (
            resolved_pin(self.pinned, releases) if self.workspace is None else (None, None)
        )
        bares = [move for move in self.moves if isinstance(move, Bare)]
        steps = [step for move in bares for step in move.hand_steps()]
        self.placed = False
        try:
            self.move(root, version, commit, releases)
        except KeyboardInterrupt:
            if not self.placed:
                raise Failure("interrupted; moved none") from None
            moved = ", ".join(str(tree.target) for tree in self.strays)
            by_hand = f"; run the setup of each worktree it moved by hand: {moved}" if moved else ""
            raise Failure(
                f"interrupted after the moves; the config, the setups and the peers stay undone: run "
                f"`epc convert {shlex.quote(str(root))}`, then `epc sync`, which fills the peers{by_hand}"
                + (
                    f"; set up each primary made from a bare repo: run {', then '.join(f'`{step}`' for step in steps)}"
                    if steps
                    else ""
                )
            ) from None
        for move in bares:
            if move.fetch:
                move.fetch_origin()
            move.track()
        remove_emptied(root, [*self.strays, *bares], [move.target for move in self.moves])
        if self.workspace is None:
            if write_config(root, self.remotes, version, commit):
                print(f"epc: wrote {root / CONFIG}")
        elif self.remotes:
            add_to_config(root, self.remotes)
            print(f"epc: added {', '.join(self.remotes)} to {root / CONFIG}")
        problems = []
        try:
            finish(root, releases)
        except Failure as error:
            problems.append(str(error))
        workspace = config.load_workspace(root)
        for tree in self.strays:
            try:
                setup(workspace, tree.name, tree.target)
            except Failure as error:
                problems.append(str(error))
        from . import worktree  # worktree imports this module

        for branch, repos in self.peers.items():
            try:
                plans = worktree.feature_peers(workspace, branch, repos)
                for plan in plans:
                    worktree.check_gone(workspace, plan.repo, plan.target)
                problems += worktree.add_all(workspace, plans)
            except Failure as error:
                problems.append(str(error))
        if self.workspace is not None:
            for name in self.remotes:
                worktree.add_peers(root, name)
        if problems:
            raise Failure("; ".join(problems))
        return 0


def foreign_checkouts(workspace: layout.Workspace, target: Path) -> list[Refusal]:
    root = workspace.root
    if target == root:
        return []
    top = layout.checkout_root(target, top=root)
    tops = [top] if top else [sub for sub in layout.subfolders(target) if (sub / ".git").exists()]
    return [
        Refusal(
            f"{found} sits in the workspace {root} and is no checkout of the workspace",
            f"move it out of the workspace, then run `epc convert <path> --dir {shlex.quote(str(root))}`",
            user=True,
        )
        for found in tops
        if layout.place(workspace, found).kind is None
    ]


def relay(held: Path, target: Path, worktrees: bool, rerun: str) -> Plan:
    workspace = config.load_workspace(held)
    primaries = [(repo, layout.path(workspace, repo)) for repo in workspace.repos]
    moves = [Move(repo, primary, primary) for repo, primary in primaries if is_primary(primary)]
    return Plan(
        held,
        workspace,
        moves,
        foreign_checkouts(workspace, target),
        worktrees=worktrees,
        rerun=rerun,
        relay=True,
    )


def convert(
    paths: Sequence[str] = (),
    directory: str | None = None,
    dry_run: bool = False,
    worktrees: bool = False,
    cwd: str | Path | None = None,
    releases: launcher.Releases | None = None,
) -> int:
    """Converts the checkouts of the [<name>=]<path> arguments paths, default the current directory.
    One path without directory becomes a workspace in place; several, or a directory, join one.
    Without worktrees, a linked worktree outside the layout or a bare repo refuses.
    dry_run prints the plan and changes nothing, exiting 1 where a refusal stands."""
    cwd = Path(cwd or Path.cwd())
    specs = [spec(path, url=False) for path in paths] or [Spec(".", None, ".")]
    rerun = shlex.join(
        ["epc", "convert", *paths, *(["--dir", directory] if directory else []), "--worktrees"]
    )
    if len(specs) == 1 and directory is None:
        target = (cwd / specs[0].value).resolve()
        if not target.is_dir():
            raise Failure(f"{target} is no folder")
        held = layout.find_workspace(target)
        if held:
            plan = relay(held, target, worktrees, rerun)
        else:
            root, moves, refusals = in_place(target, specs[0].name)
            plan = Plan(root, None, moves, refusals, worktrees=worktrees, rerun=rerun)
    else:
        plan = Plan(*joined(specs, directory, cwd), worktrees=worktrees, rerun=rerun)
    if dry_run:
        for line in plan.lines():
            print(f"epc: {line}")
        if plan.refusals:
            raise Failure(
                f"the dry run changed nothing; {len(plan.refusals)} refused, each named above with its fix"
            )
        print("epc: a dry run: changed nothing")
        return 0
    if plan.refusals:
        if plan.unplaced:
            for line in plan.lines(refusals=False):
                print(f"epc: {line}")
        raise Failure("; ".join(map(str, plan.refusals)))
    for line in plan.lines():
        print(f"epc: {line}")
    sys.stdout.flush()
    return plan.run(releases)


def clone_into(url: str, path: str | Path, cwd: str | Path) -> str:
    git("clone", "-q", "--", url, str(path), cwd=cwd)
    return git("remote", "get-url", "origin", cwd=path)


def fork_target(found: Spec) -> tuple[provider.GitHub, str]:
    """(the code host, the owner/repo there) of the upstream URL of the Spec found;
    refuses a URL no host serves."""
    from . import provider

    host, upstream = provider.provider(found.value)
    if host is None:
        raise Failure(f"--fork takes the URL of a repo on GitHub: {found.value}")
    assert upstream is not None
    return host, upstream


def take_forks(specs: list[Named], cwd: Path, rerun: str) -> tuple[list[Named], dict[str, str]]:
    """(a Spec per spec of specs naming the user's fork of its URL, name -> upstream URL):
    finds the user's fork of each upstream, else makes one,
    waits up to FORK_WAIT seconds until the host serves it, then turns its issues on,
    each host request with the user's token.
    A fork it makes prints a note that its Actions start off;
    once the forks are served, a note names the install page of the agents' app
    where its installation leaves one out.
    A host failure names its step and rerun; past the wait it refuses, naming the fork and rerun."""
    from . import agent
    from . import provider

    targets = [fork_target(found) for found in specs]
    sessions, forks, upstreams, served = {}, [], {}, []
    for found, (host, upstream) in zip(specs, targets):
        step = f"finding the user's fork of {upstream}"
        try:
            if host.name not in sessions:
                sessions[host.name] = provider.user_session(host)
            session = sessions[host.name]
            if (session.token_user.get("login") or "").lower() == upstream.split("/")[0].lower():
                raise Failure(f"{upstream} is the user's own repo; add it without --fork")
            fork, made = session.user_fork(upstream), False
            if fork is None:
                step = f"making the fork of {upstream}"
                fork, made = session.make_fork(upstream)
                parent = session.parent(fork)
                if (parent or "").lower() != upstream.lower():
                    fix = (
                        f"add {parent} with --fork, or run `{rerun}` again"
                        if parent
                        else f"run `{rerun}` again"
                    )
                    raise Failure(
                        f"the host answers {fork}, a fork of {parent or 'no repo'}, as the user's fork of "
                        f"{upstream}; {fix} once {fork} is gone"
                    )
            if made:
                print(
                    f"epc: made the fork {fork} of {upstream}; its Actions start off: turn them on at "
                    f"{host.actions_page(fork)} where its workflows should run",
                    flush=True,
                )
            step = f"reading the default branch of the fork {fork}"
            await_fork(session, fork, upstream, rerun)
            step = f"turning on the issues of the fork {fork}"
            if session.turn_on_issues(fork):
                print(f"epc: turned on the issues of the fork {fork}")
        except provider.HostError as error:
            raise Failure(
                f"{step} failed on {host.name}: {agent.answer(error)}; run `{rerun}` again"
            ) from None
        forks.append(Named(found.given, found.name, host.fork_url(found.value, fork)))
        upstreams[found.name] = found.value
        served.append(fork)
    install = install_note(cwd, served)
    if install:
        print(install)
    return forks, upstreams


def await_fork(session: provider.Session, fork: str, upstream: str, rerun: str) -> None:
    branch = session.default_branch(fork) or session.default_branch(upstream)
    began, pause = time.monotonic(), FORK_PAUSE
    while not session.serves(fork, branch):
        if time.monotonic() - began >= FORK_WAIT:
            raise Failure(
                f"{session.host.name} serves no fork {fork} of {upstream} after {FORK_WAIT} s; run `{rerun}` "
                "again once the host serves the fork"
            )
        time.sleep(pause)
        pause = min(pause * 2, FORK_PAUSE_MAX)


def install_note(cwd: str | Path, forks: list[str]) -> str | None:
    """The note naming the install page of the agents' app where its installation leaves out forks,
    or what left the installation unread; None without the app or where it covers each fork."""
    from . import agent
    from . import provider

    if not forks:
        return None
    try:
        slug, left = agent.uninstalled(cwd, forks)
    except agent.NoApp:
        return None
    except agent.Failure as error:
        return f"epc: the agents' app is unread: {error}"
    except provider.HostError as error:
        return f"epc: the agents' app's installation on {', '.join(forks)} is unread: {agent.answer(error)}"
    return f"epc: {agent.not_installed(slug, ', '.join(left))}" if left else None


def add_to_config(root: str | Path, repos: dict[str, dict[str, str]]) -> None:
    path = Path(root) / CONFIG
    data = json.loads(path.read_text(encoding="utf-8"))
    for name, remotes in repos.items():
        data["repos"][name] = {"remotes": remotes}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def checked_clone(url: str, path: Path, name: str, cwd: str | Path, held: dict[str, str]) -> str:
    """Clones url into path as the repo name and returns its origin;
    a clone whose own epicycle.json or hooks the shims refuse, or whose origin held,
    origin -> repo name, holds, is removed, naming the repo."""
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


def clone_all(
    specs: Iterable[Named],
    root: Path,
    cwd: str | Path,
    held: dict[str, str],
    upstreams: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Clones each of specs into <root>/main/<name>, checking each, and returns name -> its remotes,
    remote name -> URL as git reads it; any failure removes every clone made. held:
    origin -> repo name of the repos already listed; upstreams:
    name -> the URL each clone adds and fetches as its remote upstream."""
    held, entries, made, upstreams = dict(held), {}, [], upstreams or {}
    try:
        for found in specs:
            target = root / layout.PRIMARY / found.name
            target.parent.mkdir(parents=True, exist_ok=True)
            origin = checked_clone(found.value, target, found.name, cwd, held)
            made.append(target)
            entries[found.name] = {"origin": origin}
            if found.name in upstreams:
                git("remote", "add", config.UPSTREAM, upstreams[found.name], cwd=target)
                git("fetch", "-q", config.UPSTREAM, cwd=target)
                entries[found.name][config.UPSTREAM] = git(
                    "remote", "get-url", config.UPSTREAM, cwd=target
                )
            held[origin] = found.name
            print(f"epc: cloned {found.value} into {target}")
    except BaseException:
        for target in made:
            shutil.rmtree(target, ignore_errors=True)
        raise
    return entries


def repo_add(
    urls: Sequence[str],
    cwd: str | Path | None = None,
    releases: launcher.Releases | None = None,
    fork: bool = False,
) -> int:
    """Adds the repos of the [<name>=]<url> arguments urls to the workspace holding cwd.
    Clones every one and checks it before listing any,
    lists them in the config and lays the workspace out once.
    A feature or task folder made with the default peers gets a peer of each,
    a failed layout included; epc sync adds a peer left out.
    A repo the workspace already lists keeps its checkout.
    With fork, each URL is an upstream and the clone is the user's fork of it (take_forks)."""
    cwd = Path(cwd or Path.cwd())
    given = " ".join(urls)
    flag = "--fork " if fork else ""
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(f"runs inside a workspace; run `epc clone {flag}{given}`")
    specs = [spec(url) for url in urls]
    twin = twin_specs(specs)
    if twin:
        raise Failure(twin)
    workspace = config.load_workspace(root)
    # The listed repos: name -> the origin keeping its checkout.
    new, listed = [], {}
    for found in specs:
        rename = f"; run `epc repo add {flag}{other_name(found.value, found.name)}={found.value}`"
        if found.name in workspace.repos:
            listed[found.name] = (
                listed_origin(workspace, found, cwd, "the workspace", rename)
                if fork
                else found.value
            )
            if not fork:
                check_listed(workspace, found.name, found.value, cwd, "the workspace", rename)
            continue
        shared = next(
            (
                held
                for held, entry in workspace.repos.items()
                if (same_repo if fork else same_origin)(found.value, config.origin(entry), cwd)
                or fork
                and (forked := config.upstream(entry))
                and same_repo(found.value, forked, cwd)
            ),
            None,
        )
        if shared:
            raise Failure(f"the workspace holds {found.value} as {shared}")
        twin = next((held for held in workspace.repos if held.lower() == found.name.lower()), None)
        if twin:
            raise Failure(
                f"the workspace holds {twin}, one name with {found.name} ignoring case{rename}"
            )
        target = root / layout.PRIMARY / found.name
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} exists")
        new.append(found)
    for name, url in listed.items():
        listed_repo(workspace, name, url, cwd, "the workspace")
    upstreams = {}
    if fork:
        new, upstreams = take_forks(new, cwd, f"epc repo add --fork {given}")
        for found in new:
            held = next(
                (
                    name
                    for name, entry in workspace.repos.items()
                    if config.upstream(entry) is None
                    and same_repo(found.value, config.origin(entry), cwd)
                ),
                None,
            )
            if held:
                raise Failure(
                    unlisted_upstream(workspace, held, upstreams[found.name], "the workspace")
                )
    added = clone_all(
        new,
        root,
        cwd,
        {config.origin(entry): name for name, entry in workspace.repos.items()},
        upstreams,
    )
    if added:
        add_to_config(root, added)
        print(f"epc: added {', '.join(added)} to {root / CONFIG}")
    failed = []
    try:
        finish(root, releases)
    except (Failure, config.ConfigError) as error:
        failed.append(str(error))
    from . import worktree  # worktree imports this module

    for name in added:
        try:
            worktree.add_peers(root, name)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0
