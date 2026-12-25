"""Builds a workspace around its primary checkouts and keeps its config, pin and harness."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal
from typing import TypeVar
from typing import overload

from . import config
from . import harness
from . import hooks
from . import launcher
from . import layout
from . import lock
from . import notes
from . import style
from .git import Failure
from .git import git
from .git import has_ref
from .git import is_bare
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


def is_relative_path(url: str) -> bool:
    colon, slash = url.find(":"), url.find("/")
    return (
        "://" not in url
        and not (colon != -1 and (slash == -1 or colon < slash))
        and not os.path.isabs(url)
    )


def repo_key(host: str, repo: str) -> str:
    """The key of the repo owner/repo on the code host named host."""
    return f"{host}/{repo.lower()}"


def url_key(url: str, cwd: str | Path) -> str:
    """One text for url, a remote URL read from cwd: repo_key on a known code host,
    else the path of a local repo, else url."""
    from . import provider

    host, repo = provider.provider(url)
    if host is not None and repo is not None:
        return repo_key(host.name, repo)
    local = Path(cwd) / url
    return str(local.resolve()) if is_relative_path(url) or local.exists() else url


def same_origin(url: str, origin: str, cwd: str | Path) -> bool:
    """url, as typed in cwd, names the repo of origin, a URL git or the config holds:
    as typed, or as git's insteadOf rewrites it."""
    held = url_key(origin, cwd)
    if url_key(url, cwd) == held:
        return True
    rewritten = read_git("ls-remote", "--get-url", url, cwd=cwd)
    return rewritten is not None and url_key(rewritten, cwd) == held


def local_pin(primaries: Iterable[str | Path]) -> tuple[str | None, ...] | None:
    """(version, commit or None) of the newest release a primary names, read from disk;
    None if none names one."""
    pins = [launcher.read_pin(primary) for primary in primaries]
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
    data = {
        "repos": {name: {"remotes": remotes} for name, remotes in repos.items()},
        "version": version,
    }
    if commit:
        data["commit"] = commit
    with harness.alone_where_possible(root):
        if path.exists():
            return False
        layout.write_whole(path, json.dumps(data, indent=2) + "\n")
    return True


def run_keeping_shims(
    root: str | Path, managed: bool, run: Callable[[], R], passed: Callable[[R], bool]
) -> R:
    """The result of run, a command of the repo's in root, followed by hooks.keep_shims.
    managed: whether root is a checkout of a managed repo.
    A failure of keep_shims raises Failure where passed holds for the result;
    else it is printed, and the command's own failure stands."""
    good = False
    try:
        result = run()
        good = passed(result)
        return result
    finally:
        try:
            hooks.keep_shims(root, managed)
        except config.ConfigError as error:
            if good:
                raise Failure(str(error)) from None
            print(f"epc: {error}", file=sys.stderr, flush=True)


def run_checkout(
    workspace: layout.Workspace, repo: str, root: str | Path, key: str
) -> config.Config:
    """Runs checkout.<key> of the checkout of repo at root, from root; returns the Config it read.
    Prints the command on one line of stderr before it starts.
    A setup prints the line of config.unread.
    A non-zero exit, or a config the kit refuses, raises Failure naming the checkout."""
    try:
        commands = config.checkout_commands(workspace, repo, root)
    except config.ConfigError as error:
        raise Failure(f"cannot run checkout.{key} in {root}: {error}") from None
    unread = config.unread(workspace, repo, root)
    if unread and key == "setup":
        print(f"epc: {unread}", file=sys.stderr, flush=True)
    command = commands.checkout.get(key)
    if command:
        assert not lock.holds_any(), f"{command} would run under the locks {lock.HELD}"

        def start() -> subprocess.CompletedProcess[bytes]:
            said = style.escaped(command)
            print(f"epc: running checkout.{key} of {root}: {said}", file=sys.stderr, flush=True)
            # epc's stdout holds its own lines alone, which the autopilot reads.
            return subprocess.run(command, shell=True, cwd=root, env=config.project_env(), stdout=2)

        if key == "setup":
            managed = config.managed(workspace, repo)
            run = run_keeping_shims(root, managed, start, lambda ran: ran.returncode == 0)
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


def write_shims(workspace: layout.Workspace) -> list[str]:
    """Writes the hook shims of each managed repo's present primary checkout;
    returns the failures."""
    failed = []
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if config.managed(workspace, repo) and (primary / ".git").exists():
            try:
                hooks.write_shims(primary)
            except config.ConfigError as error:
                failed.append(str(error))
    return failed


def place_versions(
    workspace: layout.Workspace, releases: launcher.Releases | None = None
) -> list[str]:
    """Fetches each missing release that the workspace or a managed repo's present primary pins;
    returns the failures.
    A workspace pinned to main runs none of them."""
    if workspace.version == layout.MAIN:
        return []
    managed = (repo for repo in workspace.repos if config.managed(workspace, repo))
    primaries = [layout.path(workspace, repo) for repo in managed]
    pins = [(workspace.version, workspace.commit)]
    pins += [launcher.read_pin(primary) for primary in primaries if (primary / ".git").exists()]
    failed = []
    for version, commit in dict.fromkeys(pins):
        if launcher.release_key(version):
            try:
                launcher.workspace_release(workspace, version, commit, releases)
            except (launcher.Failure, OSError) as error:
                failed.append(f"cannot fetch {version}: {error}")
    return failed


def pin_note(workspace: layout.Workspace, repo: str) -> tuple[bool, str] | None:
    """(whether the primary checkout of repo pins a newer release than the workspace,
    both pins with the update that joins them); None unless they are two releases."""
    pinned = launcher.read_pin(layout.path(workspace, repo))[0]
    repos, own = launcher.release_key(pinned), launcher.release_key(workspace.version)
    if repos is None or own is None or repos == own:
        return None
    ahead = repos > own
    where = workspace.root if ahead else f"a task worktree of {repo}"
    return ahead, (
        f"pins {pinned}, and the workspace {workspace.version}; run `epc update` in {where}"
    )


def lay_out(root: str | Path, releases: launcher.Releases | None = None) -> layout.Workspace:
    """Completes the workspace at root around its primary checkouts:
    places the version folders its config and the primaries pin,
    writes the shims of each managed repo's present primary and the harness,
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
    failed = place_versions(workspace, releases)
    failed += write_shims(workspace)
    harness.write(workspace.root)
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


def stored_url(name: str, url: str) -> str:
    """The URL epc keeps of url, given for the repo name:
    without its user part, whose loss a line on stderr names."""
    bare = layout.bare_url(url)
    if bare != url:
        print(
            f"epc: dropped the credentials in the URL of {name}; git asks its credential helper",
            file=sys.stderr,
        )
    return bare


@overload
def spec(given: str, url: Literal[True] = True) -> Named: ...
@overload
def spec(given: str, url: Literal[False]) -> Spec: ...
def spec(given: str, url: bool = True) -> Spec:
    head, equals, rest = given.partition("=")
    if equals and head and "/" not in head and ":" not in head:
        if not config.names_repo_folder(head):
            raise Failure(f"{head!r} names no repo folder: {config.REPO_NAME_RULE}")
        value = stored_url(head, rest)
        return Named(f"{head}={value}", head, value)
    bare = layout.bare_url(given)
    if not url:
        return Spec(bare, None, bare)
    name = repo_name(bare)
    return Named(bare, name, stored_url(name, given))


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
    if not write_config(root, {}, *pin([], releases)):
        raise Failure(f"another command made the workspace {root}; run `epc repo add <url>` there")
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
    The pin: the newest release a repo pins, else, and with fork, the newest release.
    A workspace already holding each repo keeps its checkouts and config.
    With fork, each URL is an upstream, as repo add does."""
    cwd = Path(cwd or Path.cwd())
    specs = [spec(url) for url in urls]
    given = " ".join(found.given for found in specs)
    add = f"epc repo add {'--fork ' if fork else ''}{given}"
    rerun = f"epc clone --fork {given}" + (f" --dir {shlex.quote(str(path))}" if path else "")
    if layout.find_workspace(cwd):
        raise Failure(f"runs outside a workspace; run `{add}` in this workspace")
    if fork:
        harness.user_only(rerun)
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
        raise Failure(
            f"{root} exists and is no empty folder; move it aside or name another with --dir"
        )
    upstreams = {}
    if fork:
        specs, upstreams = take_forks(specs, cwd, rerun)
    made = not root.exists()
    root.mkdir(parents=True, exist_ok=True)
    try:
        added = clone_all(specs, root, cwd, {}, upstreams)
        pinning = [] if fork else [root / layout.PRIMARY / found.name for found in specs]
        pinned = pin(pinning, releases)
    except BaseException:
        shutil.rmtree(root if made else root / layout.PRIMARY, ignore_errors=True)
        raise
    if not write_config(root, added, *pinned):
        found = (
            f"{name}={shlex.quote(remotes[config.UPSTREAM if fork else 'origin'])}"
            for name, remotes in added.items()
        )
        raise Failure(
            f"another command made the workspace {root}; the clones stay in {root / layout.PRIMARY}: "
            f"move {', '.join(added)} aside, then run "
            f"`epc repo add {'--fork ' if fork else ''}{' '.join(found)}` in {root}"
        )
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
    Refuses an entry listing no upstream, naming repo add, and one listing another upstream,
    naming the workspace as holder and the way out, "; <fix>", as hint."""
    entry = workspace.repos[found.name]
    upstream = config.upstream(entry)
    if upstream is None:
        raise Failure(
            f"{holder} holds {found.name} from {config.origin(entry)} listing no upstream; "
            f"run `epc repo add --fork {found.value}` there"
        )
    if not same_origin(found.value, upstream, cwd):
        raise Failure(
            f"{holder} holds {found.name} listing upstream {upstream}, and {found.value} is another "
            f"upstream{hint}"
        )
    return config.origin(entry)


def listed_fork(
    workspace: layout.Workspace, found: Named, cwd: str | Path, rerun: str
) -> tuple[str, str] | None:
    """(name, kind) of the listed repo that --fork of found's URL means, else None. The kind:
    "origin" where its origin is the URL and it lists no upstream,
    "upstream" where it lists the URL as upstream,
    "fork" where it lists no upstream and the host calls its origin a fork of the URL.
    A repo the host refuses to show prints a line and is passed over.
    Another host failure names rerun."""
    from . import agent
    from . import provider

    host, upstream = fork_target(found)
    bare = {
        name: config.origin(entry)
        for name, entry in workspace.repos.items()
        if config.upstream(entry) is None
    }
    for name, url in bare.items():
        if same_origin(found.value, url, cwd):
            return name, "origin"
    for name, entry in workspace.repos.items():
        listed = config.upstream(entry)
        if listed and same_origin(found.value, listed, cwd):
            return name, "upstream"
    session = None
    for name, url in bare.items():
        held_host, repo = provider.provider(url)
        if held_host is not host:
            continue
        assert repo is not None
        try:
            session = session or provider.user_session(host)
            parent = session.parent(repo)
        except provider.HostError as error:
            if error.status in (403, 404) and not error.limited:
                print(
                    f"epc: left {name} out of the search for a fork of {upstream}: "
                    f"{host.name} answers {error.status} for {repo}"
                )
                continue
            raise Failure(
                f"reading {repo} failed on {host.name}: {agent.answer(error)}; run `{rerun}` again"
            ) from None
        if (parent or "").lower() == upstream.lower():
            return name, "fork"
    return None


def check_origin(
    workspace: layout.Workspace, repo: str, url: str, cwd: str | Path, rerun: str
) -> None:
    """Refuses url as the new origin of repo where another repo lists it as origin,
    with the steps that combine the two."""
    from . import combine  # combine imports this module

    for other, entry in workspace.repos.items():
        if other != repo and same_origin(url, config.origin(entry), cwd):
            steps = combine.leaving(workspace, other, f" --repo {repo}")
            raise Failure(f"{url} is the origin of {other}; {steps}, then run `{rerun}` again")


def check_unforked(
    workspace: layout.Workspace, name: str, upstream: str, cwd: str | Path, rerun: str
) -> None:
    """Refuses to add upstream to the primary checkout of name where it is missing,
    or holds another upstream or origin than listed."""
    primary = layout.path(workspace, name)
    if not (primary / ".git").exists():
        raise Failure(f"{primary} holds no checkout; run `epc sync`, then `{rerun}` again")
    held = read_git("remote", "get-url", config.UPSTREAM, cwd=primary)
    if held and not same_origin(upstream, held, cwd):
        raise Failure(
            f"{primary} holds {held} as its remote {config.UPSTREAM}; run "
            f"`git -C {shlex.quote(str(primary))} remote remove {config.UPSTREAM}`, then `{rerun}` again"
        )
    check_listed(workspace, name, config.origin(workspace.repos[name]), cwd, "the workspace")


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
            raise Failure(
                f"{primary} has the origin {held}, and {workspace.root / CONFIG} lists {url}; "
                f"to keep {held}, set `repos.{name}.remotes.origin` to it there; to keep {url}, "
                f"run `git -C {shlex.quote(str(primary))} remote set-url origin {shlex.quote(url)}`"
            )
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
    given = version
    if version:
        commit = releases.resolve(version)
    elif before and not update:
        version, commit = before, workspace.commit or releases.resolve(before)
    else:
        version, commit = releases.newest()
    tree = launcher.workspace_release(workspace, version, commit, releases)
    with notes.shown(releases, before, version if update else None):
        if (before, workspace.commit) == (version, commit):
            print(f"epc: the workspace runs {version} ({launcher.short(commit)})")
        else:
            with harness.alone(root):
                text, data = config.read(root)
                if not given:
                    command = "update" if update else "install"
                    refuse_moved("the workspace", before, data.get("version"), version, command)
                # Until the pin is written, another command may delete the folder: place it again.
                tree = launcher.workspace_release(workspace, version, commit, releases)
                layout.write_whole(root / CONFIG, config.pinned_text(text, data, version, commit))
            print(
                f"epc: the workspace moved from {before or 'no pin'} to {version} ({launcher.short(commit)}); "
                "each repo keeps its own pin"
            )
        if launcher.same_kit(tree, harness.KIT):
            return write_harness(root)
        # Each version writes the harness by its own rules.
        command = tree / launcher.COMMAND
        env = dict(config.project_env(), **{launcher.INSTALLER: "1"})
        sys.stdout.flush()
        return subprocess.run([str(command), "install"], cwd=root, env=env).returncode


def refuse_moved(
    what: str, before: str | None, held: str | None, target: str | None, command: str
) -> None:
    """Refuses to pin what, read at the version before, where another command has moved it to held,
    unless that is the target."""
    if held not in (before, target):
        raise Failure(
            f"another command moved {what} from {before or 'no pin'} to {held or 'no pin'}; "
            f"run `epc {command}` again"
        )


def write_harness(root: str | Path) -> int:
    harness.write(root)
    return 0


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


def fetch(primary: str | Path, remote: str, *refspecs: str) -> None:
    """Fetches refspecs from remote, pruning under their destinations alone,
    whatever git's settings say of tags and pruning."""
    git(
        *("fetch", "--quiet", "--prune", "--no-tags", "--no-recurse-submodules"),
        *("--no-write-fetch-head", "--refmap=", remote, *refspecs),
        cwd=primary,
    )


def fetch_remote(primary: str | Path, remote: str) -> None:
    """Fetches the branches of the listed remote and sets its HEAD."""
    fetch(primary, remote, f"+refs/heads/*:refs/remotes/{remote}/*")
    # A remote with no HEAD of its own leaves none here.
    read_git("remote", "set-head", remote, "--auto", cwd=primary)


def set_remote(workspace: layout.Workspace, repo: str, remotes: dict[str, str], rerun: str) -> None:
    """Lists remotes, name -> URL, in the primary checkout of repo and in its config, fetched.
    A new origin takes its pushes too; with an upstream beside it, a line says what moved.
    rerun: the command to run again where git cannot read a URL."""
    from . import sync  # sync imports this module

    primary = layout.path(workspace, repo)
    if "origin" in remotes:
        check_origin(workspace, repo, remotes["origin"], primary, rerun)
    for url in remotes.values():
        try:
            sync.ls_remote(primary, url)
        except Failure:
            raise Failure(
                f"git cannot read {url}; get `git ls-remote {shlex.quote(url)}` to pass, "
                f"then run `{rerun}` again"
            ) from None
    listed = {
        name: git("ls-remote", "--get-url", url, cwd=primary) for name, url in remotes.items()
    }
    with harness.alone(workspace.root):
        merged_config(workspace.root, {repo: listed})
        held = git("remote", cwd=primary).splitlines()
        for remote, url in remotes.items():
            git("remote", "set-url" if remote in held else "add", remote, url, cwd=primary)
        if "origin" in remotes:
            read_git("config", "--unset-all", "remote.origin.pushurl", cwd=primary)
        listed = {name: git("remote", "get-url", name, cwd=primary) for name in remotes}
        add_to_config(workspace.root, {repo: listed})
    if "origin" in remotes and config.UPSTREAM in remotes:
        print(
            f"epc: origin of {repo} is now {remotes['origin']}, where pushes go too, and "
            f"{remotes[config.UPSTREAM]} is upstream; "
            "open issues and PRs stay on the upstream, and epc reads those of origin"
        )
    for remote in remotes:
        fetch_remote(primary, remote)
    set_gh_default(primary)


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


def merged_config(root: str | Path, repos: dict[str, dict[str, str]]) -> dict[str, Any]:
    """The config at root as it is now, with repos, name -> its remotes, listed;
    refuses one that breaks a rule, and one the user may not write."""
    layout.refuse_read_only(Path(root) / CONFIG)
    data = config.read_object(root)
    if isinstance(data.get("repos"), dict):
        for name, remotes in repos.items():
            data["repos"].setdefault(name, {}).setdefault("remotes", {}).update(remotes)
    found = config.workspace_problems(data)
    if found:
        raise Failure(f"{Path(root) / CONFIG} cannot list {', '.join(repos)}: {'; '.join(found)}")
    return data


def add_to_config(root: str | Path, repos: dict[str, dict[str, str]]) -> None:
    """A caller that changes a checkout it lists holds harness.alone from before that change,
    so a refusal leaves the checkout as it was."""
    with harness.alone(root):
        data = merged_config(root, repos)
        layout.write_whole(Path(root) / CONFIG, json.dumps(data, indent=2) + "\n")


def set_managed(root: str | Path, names: Iterable[str], managed: bool) -> list[str]:
    """Records in the config at root whether the user accepted the files of the listed repos names;
    prints and returns each repo it changes."""
    with harness.alone(root):
        layout.refuse_read_only(Path(root) / CONFIG)
        data = config.read_object(root)
        changed = [
            name for name in names if data["repos"][name].get(config.MANAGED.name) is not managed
        ]
        for name in changed:
            data["repos"][name][config.MANAGED.name] = managed
        if changed:
            layout.write_whole(Path(root) / CONFIG, json.dumps(data, indent=2) + "\n")
    for name in changed:
        print(f"epc: {name} is {'managed' if managed else 'unmanaged'}")
    return changed


def leave_alone(root: str | Path, names: Iterable[str]) -> None:
    """Records that the user left the listed repos names alone,
    and removes what the kit wrote for them: their hook shims and their harness entries."""
    names = list(names)
    set_managed(root, names, False)
    workspace = config.load_workspace(root)
    for name in names:
        path = layout.path(workspace, name)
        if (path / ".git").exists():
            hooks.remove_shims(path)
    harness.write(root)


def check_own(path: Path) -> None:
    """Refuses a checkout with an invalid epicycle.json, or a hook the shims would replace."""
    if (path / CONFIG).is_file():
        config.load(path)
    own = hooks.own_hook(path)
    if own:
        raise config.ConfigError(f"{own} is a hook of the repo's own; move it aside")


def manage(repos: Sequence[str], managed: bool, cwd: str | Path | None = None) -> int:
    """Records managed for repos of the workspace holding cwd, all or none.
    True lays the workspace out again and runs the setup in each worktree of a repo it changes;
    False is leave_alone."""
    repos = list(dict.fromkeys(repos))
    command = config.MANAGE if managed else config.UNMANAGE
    harness.user_only(command.format(repo=" ".join(repos)))
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.OUTSIDE)
    with harness.alone(root):
        workspace, refused = config.load_workspace(root), []
        for name in repos:
            path = root / layout.PRIMARY / name
            try:
                if name not in workspace.repos:
                    raise config.ConfigError(
                        "the workspace does not list it; run `epc repo add <url>`"
                    )
                if managed and path.is_dir():
                    check_own(path)
            except config.ConfigError as error:
                refused.append(f"{name}: {error}")
        if refused:
            raise Failure(f"changed none of the repos: {'; '.join(refused)}")
        if not managed:
            leave_alone(root, repos)
            return 0
        changed = set_managed(root, repos, True)
    failed = []
    try:
        finish(root, None)
    except Failure as error:
        failed.append(str(error))
    workspace = config.load_workspace(root)
    for place in layout.checkouts(workspace):
        if place.repo in changed and place.root and place.kind != "primary":
            try:
                setup(workspace, place.repo, place.root)
            except Failure as error:
                failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0


def checked_clone(url: str, path: Path, name: str, cwd: str | Path, held: dict[str, str]) -> str:
    """Clones url into path as the repo name and returns its origin;
    a clone whose own epicycle.json or hooks the shims refuse, or whose origin held,
    origin -> repo name, holds, is removed, naming the repo."""
    origin = clone_into(url, path, cwd)
    try:
        if origin in held:
            raise config.ConfigError(f"the workspace holds its origin {origin} as {held[origin]}")
        if (path / CONFIG).is_file():
            check_own(path)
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
    """Clones each of specs into <root>/main/<name> and returns
    name -> {remote: URL as git reads it}.
    One failure removes every clone made.
    held: origin -> name of the repos already listed, which no clone may repeat.
    upstreams: name -> the URL to add and fetch as the remote `upstream`."""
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
                fetch_remote(target, config.UPSTREAM)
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
    With fork, each URL is an upstream and the clone is the user's fork of it (take_forks);
    a listed repo of that URL or of a fork of it (listed_fork) gets the two remotes."""
    cwd = Path(cwd or Path.cwd())
    specs = [spec(url) for url in urls]
    given = " ".join(found.given for found in specs)
    flag = "--fork " if fork else ""
    rerun = f"epc repo add {flag}{given}"
    root = layout.find_workspace(cwd)
    if root is None:
        raise Failure(f"runs inside a workspace; run `epc clone {flag}{given}`")
    if fork:
        harness.user_only(rerun)
    twin = twin_specs(specs)
    if twin:
        raise Failure(twin)
    workspace = config.load_workspace(root)
    # The listed repos: name -> the origin keeping its checkout.
    new, listed = [], {}
    # With fork, the listed repos to give an upstream, and those that need a fork as origin too.
    forked, unforked = {}, []
    for found in specs:
        rename = f"; run `epc repo add {flag}{other_name(found.value, found.name)}={found.value}`"
        match = listed_fork(workspace, found, cwd, rerun) if fork else None
        if match:
            name, kind = match
            if kind == "upstream":
                print(f"epc: {name} lists {found.value} as upstream")
                listed[name] = config.origin(workspace.repos[name])
                continue
            check_unforked(workspace, name, found.value, cwd, rerun)
            if kind == "origin":
                unforked.append(Named(found.given, name, found.value))
            else:
                forked[name] = found.value
            continue
        if found.name in workspace.repos:
            if not fork:
                check_listed(workspace, found.name, found.value, cwd, "the workspace", rename)
                listed[found.name] = config.origin(workspace.repos[found.name])
                continue
            raise Failure(
                f"the workspace holds {found.name} from {config.origin(workspace.repos[found.name])}, "
                f"no fork of {found.value}{rename}"
            )
        shared = next(
            (
                held
                for held, entry in workspace.repos.items()
                if same_origin(found.value, config.origin(entry), cwd)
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
            raise Failure(f"{target} exists; move it aside, then run `{rerun}` again")
        new.append(found)
    for name, url in listed.items():
        listed_repo(workspace, name, url, cwd, "the workspace")
        if fork:
            # A run that stopped at a fetch leaves the listed remotes without their refs.
            primary = layout.path(workspace, name)
            for remote in git("remote", cwd=primary).splitlines():
                if remote in (config.UPSTREAM, "origin"):
                    fetch_remote(primary, remote)
    upstreams = {}
    if fork:
        forks, upstreams = take_forks(new + unforked, cwd, rerun)
        new, mine = forks[: len(new)], forks[len(new) :]
        for found in mine:
            remotes = {config.UPSTREAM: upstreams.pop(found.name), "origin": found.value}
            set_remote(workspace, found.name, remotes, rerun)
        for name, url in forked.items():
            set_remote(workspace, name, {config.UPSTREAM: url}, rerun)
            print(f"epc: listed {url} as upstream of {name}")
    added = clone_all(
        new,
        root,
        cwd,
        {config.origin(entry): name for name, entry in workspace.repos.items()},
        upstreams,
    )
    if added:
        try:
            add_to_config(root, added)
        except BaseException:
            for name in added:
                shutil.rmtree(root / layout.PRIMARY / name, ignore_errors=True)
            raise
        print(f"epc: added {', '.join(added)} to {root / CONFIG}")
    failed = []
    try:
        finish(root, releases)
    except (Failure, config.ConfigError, layout.LayoutError) as error:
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
