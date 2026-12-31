"""The commands that make a workspace or add repos to one: epc init, clone and repo add."""

from __future__ import annotations

import contextlib
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from . import config
from . import harness
from . import layout
from . import worktree
from .git import SECONDS
from .git import Failure
from .git import git
from .git import ls_remote
from .git import read_git
from .git import run_git
from .workspace import CONFIG
from .workspace import Named
from .workspace import Spec
from .workspace import add_to_config
from .workspace import check_clone
from .workspace import checked_clone
from .workspace import clone_into
from .workspace import drop_folder
from .workspace import finish
from .workspace import keep_sends
from .workspace import merged_config
from .workspace import own_settings_line
from .workspace import same_origin
from .workspace import set_gh_default
from .workspace import spec
from .workspace import write_config

if TYPE_CHECKING:
    from . import provider


# Seconds --fork waits for the host to serve each fork; the first pause between reads,
# doubling up to FORK_PAUSE_MAX.
FORK_WAIT = 300
FORK_PAUSE = 0.25
FORK_PAUSE_MAX = 5


def other_name(url: str, name: str) -> str:
    parts = re.split(r"[/:]", url.rstrip("/"))
    owner = parts[-2] if len(parts) > 1 else ""
    return f"{owner}-{name}" if owner and config.names_repo_folder(f"{owner}-{name}") else "<name>"


def twin_specs(specs: list[Named]) -> str | None:
    names, values = {}, {}
    for found in specs:
        held = names.setdefault(found.name.lower(), found)
        if held is not found:
            return f"{held.given} and {found.given} are both named {found.name}; rename one: <name>=<url>"
        held = values.setdefault(found.value, found)
        if held is not found:
            return f"{found.value} is given twice"
    return None


def init(path: str | Path | None = None, cwd: str | Path | None = None) -> int:
    cwd = Path(cwd or Path.cwd())
    root = (cwd / (path or ".")).resolve()
    held = layout.find_workspace(root)
    if held:
        said = "already a workspace" if held == root else f"inside the workspace {held}"
        raise Failure(f"{root} is {said}; run `epc repo add <url>` there")
    top = layout.checkout_root(root)
    if top:
        raise Failure(
            f"{root} is inside the checkout {top}; choose a folder outside {top}, or run "
            f"`epc convert {shlex.quote(str(top))}`"
        )
    if root.exists() and not root.is_dir():
        raise Failure(f"{root} is not a folder; name another folder")
    if (root / CONFIG).exists():
        again = shlex.join(["epc", "init", *([str(path)] if path else [])])
        raise Failure(
            f"{root / CONFIG} already exists and lists no repos; "
            f"move it elsewhere, then run `{again}` again"
        )
    from . import agent

    user = agent.gh_login(root)
    root.mkdir(parents=True, exist_ok=True)
    if not write_config(root, {}, user):
        raise Failure(f"another command made the workspace {root}; run `epc repo add <url>` there")
    return finish(root, [])


def add_command(specs: list[Named], fork: bool) -> str:
    """The `epc repo add` of specs, as a message names it."""
    flags = ["--fork"] if fork else []
    return shlex.join(["epc", "repo", "add", *flags, *(found.given for found in specs)])


def rename_hint(found: Named, fork: bool) -> str:
    """The way out, "; <fix>", where the workspace has another repo of found's name."""
    name = other_name(found.value, found.name)
    return f"; run `{add_command([Named(f'{name}={found.value}', name, found.value)], fork)}`"


def clone(
    urls: Sequence[str],
    path: str | Path | None = None,
    cwd: str | Path | None = None,
    fork: bool = False,
) -> int:
    """Builds a workspace at path from the [<name>=]<url> arguments urls, as init then repo add.
    path defaults to the repo's name with one URL.
    A workspace already holding each repo keeps its checkouts and config.
    With fork, each URL is an upstream, as repo add does."""
    cwd = Path(cwd or Path.cwd())
    specs = [spec(url) for url in urls]
    add = add_command(specs, fork)
    rerun = shlex.join(
        [
            *("epc", "clone", *(["--fork"] if fork else [])),
            *(found.given for found in specs),
            *(["--dir", str(path)] if path else []),
        ]
    )
    around = layout.find_workspace(cwd)
    if around:
        raise Failure(f"this folder is in the workspace {around}; to add to it, run `{add}`")
    if fork:
        harness.user_only(rerun)
    twin = twin_specs(specs)
    if twin:
        raise Failure(twin)
    if path is None and len(specs) > 1:
        raise Failure(
            f"several repos need `--dir`, the workspace's folder; run `{rerun} --dir <dir>`"
        )
    root = (cwd / (path or specs[0].name)).resolve()
    held = layout.find_workspace(root)
    if held and held != root:
        raise Failure(f"{root} is inside the workspace {held}; run `{add}` there")
    if held:
        workspace = config.load_workspace(root)
        unlisted = [found for found in specs if found.name not in workspace.repos]
        if unlisted:
            raise Failure(
                f"the workspace {root} does not list {', '.join(found.name for found in unlisted)}; "
                f"run `{add_command(unlisted, fork)}` there"
            )
        for found in specs:
            rename = rename_hint(found, fork)
            url = listed_origin(workspace, found, cwd, root, rename) if fork else found.value
            listed_repo(workspace, found.name, url, cwd, root)
        return finish(root, workspace.repos, rerun)
    if root.exists() and not root.is_dir():
        raise Failure(f"{root} is not a folder; choose another folder with `--dir`")
    if root.exists() and any(root.iterdir()):
        raise Failure(f"{root} is not empty; choose another folder with `--dir`")
    from . import agent

    user = agent.gh_login(root)
    upstreams = {}
    if fork:
        specs, upstreams = take_forks(specs, cwd, rerun)
    made = not root.exists()
    root.mkdir(parents=True, exist_ok=True)
    try:
        added = clone_all(specs, root, cwd, {}, upstreams)
    except BaseException:
        drop_folder(root / layout.PRIMARY)
        if made:
            drop_folder(root)
        raise
    if not write_config(root, added, user):
        found = (
            f"{name}={shlex.quote(remotes[config.UPSTREAM if fork else 'origin'])}"
            for name, remotes in added.items()
        )
        raise Failure(
            f"another command made the workspace {root}; the clones are in {root / layout.PRIMARY}: "
            f"move {', '.join(added)} out of there, then run "
            f"`epc repo add {'--fork ' if fork else ''}{' '.join(found)}` in {root}"
        )
    # From inside the workspace it made, clone refuses and repo add runs the setups.
    return finish(root, added, add if root == cwd.resolve() else rerun)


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
        checked_clone(url, primary, name, cwd)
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
            f"{holder} lists {found.name} with origin {config.origin(entry)} and no upstream; "
            f"run `epc repo add --fork {shlex.quote(found.value)}` there"
        )
    if not same_origin(found.value, upstream, cwd):
        raise Failure(
            f"{holder} lists {found.name} with upstream {upstream}, not {found.value}{hint}"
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
                f"cannot read {repo} on {host.name}: {error}; run `{rerun}` again"
            ) from None
        if (parent or "").lower() == upstream.lower():
            return name, "fork"
    return None


def check_origin(
    workspace: layout.Workspace, repo: str, url: str, cwd: str | Path, rerun: str
) -> None:
    """Refuses url as the new origin of repo where another repo lists it as origin,
    with the steps that take that repo out of the workspace."""
    for other, entry in workspace.repos.items():
        if other != repo and same_origin(url, config.origin(entry), cwd):
            folder = shlex.quote(str(layout.path(workspace, other)))
            primary = shlex.quote(str(layout.path(workspace, repo)))
            raise Failure(
                f"{url} is the origin of {other}; run `mv {folder} <new folder>`, then "
                f"`git -C <new folder> worktree repair`, delete repos.{other} from "
                f"{workspace.root / CONFIG}, run `{rerun}` again, then for each of its branches "
                f"`git -C {primary} fetch <new folder> <branch>:<type>/<slug>`, "
                "using a new branch name"
            )


def check_unforked(
    workspace: layout.Workspace, name: str, upstream: str, cwd: str | Path, rerun: str
) -> None:
    """Refuses to add upstream to the primary checkout of name where it is missing,
    or holds another upstream or origin than listed."""
    primary = layout.path(workspace, name)
    if not (primary / ".git").exists():
        raise Failure(f"{primary} has no checkout; run `epc sync`, then `{rerun}` again")
    held = read_git("remote", "get-url", config.UPSTREAM, cwd=primary)
    if held and not same_origin(upstream, held, cwd):
        raise Failure(
            f"{primary} has {held} as its remote {config.UPSTREAM}; run "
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
        raise Failure(f"{holder} lists {name} with origin {origin}, not {url}{hint}")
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
        raise Failure(f"{primary} already exists and is not a checkout")


def fetch_remote(primary: str | Path, remote: str) -> None:
    """Fetches the branches of the listed remote and sets its HEAD,
    pruning its remote-tracking branches alone, whatever git's settings say of tags and pruning.
    With upstream, origin's fetches keep the sends too."""
    git(
        *("fetch", "--quiet", "--prune", "--no-tags"),
        *("--no-write-fetch-head", "--refmap=", remote, f"+refs/heads/*:refs/remotes/{remote}/*"),
        cwd=primary,
        limited=False,  # the first fetch of a new remote takes as long as its history needs
    )
    # A remote with no HEAD of its own, or one that does not answer, leaves none here.
    with contextlib.suppress(Failure):
        args = ("remote", "set-head", remote, "--auto")
        run_git(args, primary, limited=SECONDS["ls-remote"])
    if remote == config.UPSTREAM:
        keep_sends(primary)


def set_remote(workspace: layout.Workspace, repo: str, remotes: dict[str, str], rerun: str) -> None:
    """Lists remotes, name -> URL, in the primary checkout of repo and in its config, fetched.
    A new origin takes its pushes too; with an upstream beside it, a line says what moved.
    rerun: the command to run again where git cannot read a URL."""
    primary = layout.path(workspace, repo)
    if "origin" in remotes:
        check_origin(workspace, repo, remotes["origin"], primary, rerun)
    for url in remotes.values():
        try:
            ls_remote(primary, url)
        except Failure:
            raise Failure(
                f"git cannot read {url}; once `git ls-remote {shlex.quote(url)}` succeeds, "
                f"run `{rerun}` again"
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
    A host failure names its step and rerun; past the wait it refuses, naming the fork and rerun.
    Refuses ahead of a fork a repo that checked_clone refuses."""
    from . import provider

    targets = [fork_target(found) for found in specs]
    sessions, held, forks, upstreams, served, step = {}, [], [], {}, [], ""
    try:
        for host, upstream in targets:
            step = f"finding the user's fork of {upstream}"
            if host.name not in sessions:
                sessions[host.name] = provider.user_session(host)
            session = sessions[host.name]
            if (session.token_user.get("login") or "").lower() == upstream.split("/")[0].lower():
                raise Failure(f"{upstream} is the user's own repo; add it without --fork")
            fork = session.user_fork(upstream)
            if fork:
                step = f"reading the default branch of the fork {fork}"
                await_fork(session, fork, upstream, rerun)
            held.append(fork)
        urls = {
            found.name: host.fork_url(found.value, fork) if fork else found.value
            for found, (host, _), fork in zip(specs, targets, held)
        }
        with tempfile.TemporaryDirectory() as folder:
            for name, url in urls.items():
                checked_clone(url, Path(folder) / name, name, cwd, "--depth=1")
        for found, (host, upstream), fork in zip(specs, targets, held):
            session = sessions[host.name]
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
                    of = f"a fork of {parent}" if parent else "not a fork"
                    raise Failure(
                        f"the host gives {fork} as the user's fork of {upstream}, but it is {of}; "
                        f"once {fork} is gone, {fix}"
                    )
                if made:
                    print(
                        f"epc: made the fork {fork} of {upstream}; its Actions are off: to run its "
                        f"workflows, turn them on at {host.actions_page(fork)}",
                        flush=True,
                    )
                step = f"reading the default branch of the fork {fork}"
                await_fork(session, fork, upstream, rerun)
            step = f"turning on the issues of the fork {fork}"
            if session.turn_on_issues(fork):
                print(f"epc: turned on the issues of the fork {fork}")
            forks.append(Named(found.given, found.name, host.fork_url(found.value, fork)))
            upstreams[found.name] = found.value
            served.append(fork)
    except provider.HostError as error:
        raise Failure(f"{step} failed on {host.name}: {error}; run `{rerun}` again") from None
    install = install_note(cwd, served)
    if install:
        print(install)
    return forks, upstreams


def await_fork(session: provider.Session, fork: str, upstream: str, rerun: str) -> None:
    branch = session.default_branch(fork) or session.default_branch(upstream)
    began, pause = time.monotonic(), FORK_PAUSE
    while session.branch_head(fork, branch) is None:
        if time.monotonic() - began >= FORK_WAIT:
            raise Failure(
                f"{session.host.name} still does not serve the fork {fork} of {upstream} after "
                f"{FORK_WAIT} s; run `{rerun}` again once it does"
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
        return f"epc: cannot read the agents' app: {error}"
    except provider.HostError as error:
        return f"epc: cannot read the agents' app's installation on {', '.join(forks)}: {error}"
    return f"epc: {agent.not_installed(slug, ', '.join(left))}" if left else None


def clone_all(
    specs: Sequence[Named],
    root: Path,
    cwd: str | Path,
    repos: Mapping[str, Any],
    upstreams: dict[str, str],
) -> dict[str, dict[str, str]]:
    """Clones each of specs into <root>/main/<name> and returns
    name -> {remote: URL as git reads it}.
    One failure removes every clone made.
    repos: the entries that the workspace lists already.
    upstreams: name -> the URL to add and fetch as the remote `upstream`."""
    held = {config.origin(entry): name for name, entry in repos.items()}
    made, origins, entries = {}, {}, {}
    try:
        for found in specs:
            target = root / layout.PRIMARY / found.name
            target.parent.mkdir(parents=True, exist_ok=True)
            origins[found.name] = clone_into(found.value, target, cwd)
            made[found.name] = target
        for found in specs:
            target, origin = made[found.name], origins[found.name]
            check_clone(found.value, target, found.name, origin, held)
            entries[found.name] = {"origin": origin}
            if found.name in upstreams:
                git("remote", "add", config.UPSTREAM, upstreams[found.name], cwd=target)
                fetch_remote(target, config.UPSTREAM)
                entries[found.name][config.UPSTREAM] = git(
                    "remote", "get-url", config.UPSTREAM, cwd=target
                )
            held[origin] = found.name
            print(f"epc: cloned {found.value} into {target}")
            line = own_settings_line(found.name, target, root)
            if line:
                print(f"epc: {line}")
    except BaseException:
        for target in made.values():
            shutil.rmtree(target, ignore_errors=True)
        raise
    return entries


def repo_add(
    urls: Sequence[str],
    cwd: str | Path | None = None,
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
    rerun = add_command(specs, fork)
    root = layout.find_workspace(cwd)
    if root is None:
        clone_command = rerun.replace("epc repo add", "epc clone", 1)
        raise Failure(f"not in a workspace; run `{clone_command}`")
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
        rename = rename_hint(found, fork)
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
                f"the workspace lists {found.name} with origin "
                f"{config.origin(workspace.repos[found.name])}, not a fork of {found.value}{rename}"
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
            raise Failure(f"the workspace already has {found.value} as {shared}")
        twin = next((held for held in workspace.repos if held.lower() == found.name.lower()), None)
        if twin:
            raise Failure(
                f"the workspace already has {twin}, which differs from {found.name} only in case{rename}"
            )
        target = root / layout.PRIMARY / found.name
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} already exists")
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
    added = clone_all(new, root, cwd, workspace.repos, upstreams)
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
        finish(root, [*listed, *added], rerun)
    except (Failure, config.ConfigError, layout.LayoutError) as error:
        failed.append(str(error))
    for name in added:
        try:
            worktree.add_peers(root, name)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0
