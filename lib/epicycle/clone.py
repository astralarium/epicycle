"""The commands that make a workspace or add repos to one: epc init, clone and repo add."""

from __future__ import annotations

import contextlib
import functools
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Generator
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import NamedTuple

from . import config
from . import harness
from . import hooks
from . import layout
from . import style
from . import worktree
from .git import SECONDS
from .git import Failure
from .git import default_branch
from .git import git
from .git import ls_remote
from .git import read_git
from .git import run_git
from .workspace import CONFIG
from .workspace import Named
from .workspace import Spec
from .workspace import add_command
from .workspace import add_to_config
from .workspace import blocked_primary
from .workspace import check_clone
from .workspace import clone_into
from .workspace import drop_folder
from .workspace import finish
from .workspace import keep_sends
from .workspace import listed_remotes
from .workspace import mend_worktrees
from .workspace import merged_config
from .workspace import move_out
from .workspace import named_spec
from .workspace import not_primary
from .workspace import origin_command
from .workspace import own_settings_line
from .workspace import remote_url
from .workspace import repo_name
from .workspace import same_origin
from .workspace import set_gh_default
from .workspace import spec
from .workspace import url_key
from .workspace import url_keys
from .workspace import work_branch_line
from .workspace import write_config

if TYPE_CHECKING:
    from . import provider


# Seconds --fork waits for the host to serve each fork; the first pause between reads,
# doubling up to FORK_PAUSE_MAX.
FORK_WAIT = 300
FORK_PAUSE = 0.25
FORK_PAUSE_MAX = 5

# Opens the name of the folder in main/ that has a run's clones until they are whole;
# no repo name opens with a dot.
CLONING = ".cloning-"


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


def unlisted(workspace: layout.Workspace) -> dict[Path, tuple[str | None, str]]:
    """Each checkout in main/ that the workspace does not list,
    with unlisted_step of it."""
    return {
        folder: unlisted_step(workspace, folder)
        for folder in layout.subfolders(workspace.root / layout.PRIMARY)
        if folder.name not in workspace.repos and (folder / ".git").exists()
    }


def unlisted_step(workspace: layout.Workspace, folder: Path) -> tuple[str | None, str]:
    """(the `epc repo add` that lists folder as it is, ""), or where that command would refuse it,
    (None, what it is and the step that works for it)."""
    name = folder.name
    if not layout.holds_primary(workspace.root, name):
        what, step = not_primary(folder)
        return None, f"it {what}; {step}"
    twin = next((held for held in workspace.repos if held.lower() == name.lower()), None)
    if twin:
        what = f"its name differs from the listed repo {twin} only in case"
        place, url = layout.path(workspace, twin), remote_url(folder, "origin")
        # On a disk that folds case, the twin's place is folder itself.
        free = not os.path.lexists(place) or os.path.samestat(folder.lstat(), place.lstat())
        if free and url and same_origin(url, config.origin(workspace.repos[twin]), workspace.root):
            return None, f"{what}; rename it to {twin}"
        return None, f"{what}; {move_out(folder)}"
    if not config.names_repo_folder(name):
        rule = config.REPO_NAME_RULE
        return None, f"its name is not a valid repo name ({rule}); {move_out(folder)}"
    url = remote_url(folder, "origin")
    if not url:
        return None, f"it has no origin; run `{origin_command(folder)}`"
    for held, entry in workspace.repos.items():
        if same_origin(url, config.origin(entry), workspace.root):
            return None, f"it is a second clone of the listed repo {held}; {move_out(folder)}"
    return add_command([named_spec(name, url)], False), ""


def misplaced(root: Path) -> list[Path]:
    """The clones that are out of place in the workspace at root: each folder with a .git folder
    at most three levels down, outside main/, dot folders, links, checkouts and other workspaces.
    None in the home folder, where the user's other projects are."""
    if layout.is_home(root):
        return []
    found = []
    for at, names, _ in os.walk(root):
        folder, deeper = Path(at), []
        depth = len(folder.relative_to(root).parts)
        for name in names:
            sub = folder / name
            main = not depth and name.lower() == layout.PRIMARY
            if main or name.startswith(".") or os.path.islink(sub):
                continue
            if not os.path.lexists(sub / ".git"):
                if not os.path.lexists(sub / CONFIG):
                    deeper.append(name)
            elif os.path.isdir(sub / ".git"):
                found.append(sub)
        names[:] = deeper if depth < 2 else []
    return sorted(found)


class Misplaced(NamedTuple):
    """A clone of misplaced. Its line is `what; step`."""

    key: str | None  # url_key of its origin
    held: str | None  # the listed repo of its origin
    url: str | None  # its origin
    moves: bool  # whether step moves it to main/
    what: str
    step: str


def move_steps(root: Path, folder: Path, name: str, url: str | None) -> str:
    """The step that takes the clone folder to main/<name>, and where url, its origin, is given,
    lists it."""
    main = root / layout.PRIMARY
    to = shlex.quote(str(main / name))
    steps = [] if main.is_dir() else [f"`mkdir -p {shlex.quote(str(main))}`"]
    steps.append(f"`mv {shlex.quote(str(folder))} {to}`")
    steps += filter(None, [mend_worktrees(folder, to)])
    if url:
        steps.append(f"`{add_command([named_spec(name, url)], False)}`")
    return f"run {', then '.join(steps)}"


@functools.cache  # a command finds them once
def misplaced_clones(workspace: layout.Workspace) -> dict[Path, Misplaced]:
    """A Misplaced for each clone of misplaced."""
    root = workspace.root
    main = root / layout.PRIMARY
    keys = {name: url_keys(config.origin(entry), root) for name, entry in workspace.repos.items()}
    # The origins that have their clone: no other comes to main/.
    checkouts = (sub for sub in layout.subfolders(main) if (sub / ".git").exists())
    there = {url_key(url, root) for sub in checkouts if (url := remote_url(sub, "origin"))}
    found, taken = {}, {name.lower() for name in keys}
    for folder in misplaced(root):
        what = f"{folder} is a clone outside {main}"
        url = remote_url(folder, "origin")
        if not url:
            step = f"it has no origin; run `{origin_command(folder)}`"
            found[folder] = Misplaced(None, None, None, False, what, step)
            continue
        key = url_key(url, root)
        held = next((name for name, of in keys.items() if key in of), None)
        name = held or folder.name
        with contextlib.suppress(Failure):
            name = name if config.names_repo_folder(name) else repo_name(url)
        place = main / name
        if key in there:
            reason = "the workspace has a clone of its origin"
        elif not config.names_repo_folder(name):
            reason = f"its name is not a valid repo name ({config.REPO_NAME_RULE})"
        # Taken: by a folder, by an earlier step, or by a listed repo of another origin.
        elif os.path.lexists(place) or (not held and name.lower() in taken):
            reason = f"{place} is taken"
        else:
            taken.add(name.lower())
            there.add(key)
            # A listed repo's clone needs the move alone.
            step = move_steps(root, folder, name, None if held else url)
            found[folder] = Misplaced(key, held, url, True, what, step)
            continue
        step = f"move it out of {root}"
        if mend := mend_worktrees(folder, "<its new path>"):
            step += f", then run {mend}"
        found[folder] = Misplaced(key, held, url, False, f"{what}, and {reason}", step)
    return found


def unlisted_lines(workspace: layout.Workspace) -> list[tuple[bool, str]]:
    """(whether an agent can take the step, the line) on each checkout of unlisted
    and each misplaced clone."""
    lines = [
        (
            bool(command),
            f"{folder} is a checkout that the workspace's {CONFIG} does not list; "
            + (f"run `{command}`" if command else step),
        )
        for folder, (command, step) in unlisted(workspace).items()
    ]
    clones = misplaced_clones(workspace).values()
    return [*lines, *((found.moves, f"{found.what}; {found.step}") for found in clones)]


def is_origin(url: str, origin: str, cwd: str | Path, root: Path) -> bool:
    """Whether url, as typed in cwd, is the URL origin of the workspace at root itself:
    unlike same_origin, git's insteadOf does not count."""
    return url_key(url, cwd) == url_key(origin, root)


def check_new_workspace(root: Path, add: str, choose: str) -> None:
    """Refuses the resolved path root as the folder of a new workspace: the home folder,
    a folder in a workspace or in a checkout, and a file.
    add: the command that adds repos, named where root is in a workspace already.
    choose: how to name another folder, said where root is a file."""
    layout.check_home(root)
    if root.exists() and not root.is_dir():
        raise Failure(f"{root} is not a folder; {choose}")
    held = layout.find_workspace(root)
    if held:
        said = "already a workspace" if held == root else f"inside the workspace {held}"
        raise Failure(f"{root} is {said}; run `{add}` there")
    top = layout.checkout_root(root)
    if top:
        raise Failure(
            f"{root} is inside the checkout {top}; choose a folder outside {top}, or run "
            f"`epc convert {shlex.quote(str(top))}`"
        )


def init(path: str | Path | None = None, cwd: str | Path | None = None) -> int:
    cwd = Path(cwd or Path.cwd())
    root = (cwd / (path or ".")).resolve()
    check_new_workspace(root, "epc repo add <url>", "name another folder")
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
    return finish(root)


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
    check_new_workspace(root, add, "choose another folder with `--dir`")
    if root.exists() and not is_unused(root):
        raise Failure(f"{root} is not empty; choose another folder with `--dir`")
    from . import agent

    user = agent.gh_login(root)
    upstreams = {}
    if fork:
        specs, upstreams = take_forks(specs, cwd, rerun)
    made = not root.exists()
    root.mkdir(parents=True, exist_ok=True)
    try:
        remotes = {name: {config.UPSTREAM: url} for name, url in upstreams.items()}
        added = clone_all(specs, root, cwd, {}, remotes)
    except BaseException:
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
    try:
        return finish(root)
    finally:
        name_setups(root, added)


def is_unused(root: Path) -> bool:
    """Whether the folder root holds nothing but the clones that a killed run left."""
    main = root / layout.PRIMARY
    return all(
        entry == main
        and not entry.is_symlink()
        and entry.is_dir()
        and all(found.name.startswith(CLONING) for found in entry.iterdir())
        for entry in root.iterdir()
    )


def name_setups(root: Path, cloned: Iterable[str]) -> None:
    """A line for the user on each of the repos cloned that names a checkout.setup,
    which nothing runs in a primary checkout."""
    workspace = config.load_workspace(root)
    for repo in cloned:
        primary = layout.path(workspace, repo)
        try:
            command = config.checkout_commands(workspace, repo, primary).checkout.get("setup")
        except config.ConfigError:  # refused: the command's own checks name it
            continue
        if command:
            step = style.ask(f"run it in {primary} to work there")
            print(f"epc: {repo} names the setup `{style.escaped(command)}`; {step}")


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
            if error.status in (403, 404):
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
            mend = mend_worktrees(layout.path(workspace, other), "<new folder>")
            raise Failure(
                f"{url} is the origin of {other}; run `mv {folder} <new folder>`, "
                f"{f'then {mend}, ' if mend else ''}delete repos.{other} from "
                f"{workspace.root / CONFIG}, run `{rerun}` again, then for each of its branches "
                f"`git -C {primary} fetch <new folder> <branch>:<type>/<slug>`, "
                "using a new branch name"
            )


def check_present(primary: Path, repo: str, rerun: str) -> None:
    if not layout.has_checkout(primary):
        step = style.ask("run `epc sync`")
        missing = blocked_primary(primary, repo) or f"{primary} has no checkout; {step}"
        raise Failure(f"{missing}, then run `{rerun}` again")


def check_unforked(
    workspace: layout.Workspace, name: str, upstream: str, cwd: str | Path, rerun: str
) -> None:
    """Refuses to add upstream to the primary checkout of name where it is missing,
    or holds another upstream or origin than listed."""
    primary = layout.path(workspace, name)
    check_present(primary, name, rerun)
    held = remote_url(primary, config.UPSTREAM)
    if held and not same_origin(upstream, held, cwd):
        raise Failure(
            f"{primary} has {held} as its remote {config.UPSTREAM}; run "
            f"`git -C {shlex.quote(str(primary))} remote remove {config.UPSTREAM}`, then `{rerun}` again"
        )
    check_listed(workspace, name, config.origin(workspace.repos[name]), cwd)


def check_listed(
    workspace: layout.Workspace,
    name: str,
    url: str,
    cwd: str | Path,
    hint: str = "",
) -> None:
    origin = config.origin(workspace.repos[name])
    if not same_origin(url, origin, cwd):
        raise Failure(f"the workspace lists {name} with origin {origin}, not {url}{hint}")
    primary = layout.path(workspace, name)
    if layout.has_checkout(primary):
        held = layout.listed_url(primary, git("remote", "get-url", "origin", cwd=primary))
        if not same_origin(url, held, cwd):
            raise Failure(
                f"{primary} has the origin {held}, and {workspace.root / CONFIG} lists {url}; "
                f"to keep {held}, set `repos.{name}.remotes.origin` to it there; to keep {url}, "
                f"run `git -C {shlex.quote(str(primary))} remote set-url origin {shlex.quote(url)}`"
            )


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
    Refuses ahead of a fork a repo that check_clone refuses."""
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
                path = Path(folder) / name
                origin = clone_into(url, path, cwd, "--depth=1")
                check_clone(url, path, name, origin, {})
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


@contextlib.contextmanager
def staging(root: Path) -> Generator[Path]:
    """A new folder for the clones of one run in the workspace at root, on the disk of main/,
    removed on exit; main/ goes with it where the run made it and leaves it empty.
    A killed run's folder stays, and no run removes it."""
    main = root / layout.PRIMARY
    made = not main.exists()
    main.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=CLONING, dir=main))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        if made:
            drop_folder(main)


def clone_all(
    specs: Sequence[Named],
    root: Path,
    cwd: str | Path,
    repos: Mapping[str, Any],
    remotes: Mapping[str, Mapping[str, str]],
) -> dict[str, dict[str, str]]:
    """Clones each of specs and returns name -> {remote: URL as git reads it}.
    The clones move to <root>/main/<name> once all are whole;
    one failure leaves none, and a killed run no half clone there.
    repos: the entries that the workspace lists already, or is about to list.
    remotes: name -> the remotes to add and fetch beside origin, remote -> URL."""
    held = {config.origin(entry): name for name, entry in repos.items()}
    origins, entries, placed = {}, {}, []
    if not specs:
        return entries
    with staging(root) as folder:
        try:
            for found in specs:
                print(f"epc: cloning {found.value}", flush=True)
                origins[found.name] = clone_into(found.value, folder / found.name, cwd)
            for found in specs:
                made, origin = folder / found.name, origins[found.name]
                check_clone(found.value, made, found.name, origin, held)
                entries[found.name] = {"origin": origin}
                for remote, url in remotes.get(found.name, {}).items():
                    git("remote", "add", remote, url, cwd=made)
                    fetch_remote(made, remote)
                    entries[found.name][remote] = git("remote", "get-url", remote, cwd=made)
                held[origin] = found.name
            for found in specs:
                target = root / layout.PRIMARY / found.name
                try:
                    os.rename(folder / found.name, target)
                except OSError:
                    if not os.path.lexists(target):
                        raise
                    raise Failure(f"{target} already exists") from None
                placed.append(target)
                print(f"epc: cloned {found.value} into {target}")
                line = own_settings_line(found.name, target, root)
                if line:
                    print(f"epc: {line}")
        except BaseException as error:
            for target in placed:
                shutil.rmtree(target, ignore_errors=True)
            if isinstance(error, Failure):
                # The reader knows a clone by the place it was to take.
                said = str(error).replace(str(folder), str(root / layout.PRIMARY))
                raise Failure(said) from None
            raise
    return entries


def match_remotes(ws: layout.Workspace, repo: str, primary: Path) -> list[str]:
    """Adds and fetches each listed remote of repo that its checkout at primary lacks,
    and prints a line on each remote that differs from the list; returns the failures."""
    listed, failed = ws.repos[repo]["remotes"], []
    held = hooks.fetch_urls(primary)
    for name, url in listed.items():
        if name not in held:
            section = f"remote.{name}"
            own = ("config", "--local", "--get-regexp", rf"^{re.escape(section)}\.")
            try:
                # git refuses to add a name that the clone's own config has without a URL.
                if read_git(*own, cwd=primary):
                    if not read_git("config", "--get-all", f"{section}.fetch", cwd=primary):
                        refs = f"+refs/heads/*:refs/remotes/{name}/*"
                        git("config", f"{section}.fetch", refs, cwd=primary)
                    # Last: a run that stops ahead of it leaves the remote for the next one.
                    git("config", f"{section}.url", url, cwd=primary)
                else:
                    git("remote", "add", name, url, cwd=primary)
                print(f"epc: added the remote {name} {url} to {primary}")
                fetch_remote(primary, name)
            except Failure as error:
                failed.append(f"cannot set up the remote {name} of {repo}: {error}")
        elif url not in (held[name], layout.listed_url(primary, held[name])):
            print(
                f"epc: the remote {name} of {primary} is {held[name]}, but the workspace's {layout.CONFIG} "
                f"has {url}; change the wrong one"
            )
    for name in held:
        if name not in listed:
            print(
                f"epc: the remote {name} of {primary} is not in the workspace's {layout.CONFIG}; kept the remote"
            )
    return failed


def restore(workspace: layout.Workspace, name: str) -> list[str]:
    """Clones the missing checkout of the listed repo name and then adds its other listed remotes;
    returns the failures of those, which leave the checkout in place."""
    origin = config.origin(workspace.repos[name])
    clone_all([Named(origin, name, origin)], workspace.root, workspace.root, {}, {})
    return match_remotes(workspace, name, layout.path(workspace, name))


def finish_with_peers(root: Path, repos: Iterable[str], failed: Sequence[str] = ()) -> None:
    """Finishes the workspace at root, then adds the peers of each of repos,
    which joined it or got its checkout back.
    Each step runs though another failed, and one Failure names what failed,
    those of failed first."""
    failed = list(failed)
    try:
        finish(root)
    except (Failure, config.ConfigError, layout.LayoutError) as error:
        failed.append(str(error))
    for name in repos:
        try:
            worktree.add_peers(root, name)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))


def repo_add(
    urls: Sequence[str],
    cwd: str | Path | None = None,
    fork: bool = False,
) -> int:
    """Adds the repos of the [<name>=]<url> arguments urls to the workspace holding cwd.
    Clones every one and checks it before listing any,
    lists them in the config and lays the workspace out once.
    A clone of the URL that is at main/<name> already is listed as it is, and never removed.
    A feature or task folder made with the default peers gets a peer of each,
    a failed layout included; epc sync adds a peer left out.
    A repo the workspace already lists keeps its checkout and its entry;
    a missing checkout is cloned from the listed remotes, and refused with fork.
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
    new, listed, kept, restoring = [], [], [], []
    # With fork, the listed repos to give an upstream, and those that need a fork as origin too.
    forked, unforked = {}, []
    for found in specs:
        rename = rename_hint(found, fork)
        match = listed_fork(workspace, found, cwd, rerun) if fork else None
        if match:
            name, kind = match
            if kind == "upstream":
                check_present(layout.path(workspace, name), name, rerun)
                check_listed(workspace, name, config.origin(workspace.repos[name]), cwd)
                print(f"epc: {name} lists {found.value} as upstream")
                listed.append(name)
                continue
            check_unforked(workspace, name, found.value, cwd, rerun)
            if kind == "origin":
                unforked.append(Named(found.given, name, found.value))
            else:
                forked[name] = found.value
            continue
        shared = next(
            (
                held
                for held, entry in workspace.repos.items()
                if held != found.name and same_origin(found.value, config.origin(entry), cwd)
            ),
            None,
        )
        if shared:
            raise Failure(f"the workspace already has {found.value} as {shared}")
        if found.name in workspace.repos:
            if not fork:
                check_listed(workspace, found.name, found.value, cwd, rename)
                primary = layout.path(workspace, found.name)
                if blocked := blocked_primary(primary, found.name):
                    raise Failure(f"{blocked}, then run `{rerun}` again")
                # A missing checkout is restored from the listed origin, for that URL alone.
                origin = config.origin(workspace.repos[found.name])
                if not (layout.has_checkout(primary) or is_origin(found.value, origin, cwd, root)):
                    command = add_command([named_spec(found.name, origin)], False)
                    raise Failure(
                        f"the workspace lists {found.name} with origin {origin}, not {found.value}; "
                        f"to restore it, run `{command}`"
                    )
                listed.append(found.name)
                if not layout.has_checkout(primary):
                    restoring.append(found)
                continue
            raise Failure(
                f"the workspace lists {found.name} with origin "
                f"{config.origin(workspace.repos[found.name])}, not a fork of {found.value}{rename}"
            )
        twin = next((held for held in workspace.repos if held.lower() == found.name.lower()), None)
        if twin:
            raise Failure(
                f"the workspace already has {twin}, which differs from {found.name} only in case{rename}"
            )
        target = root / layout.PRIMARY / found.name
        if not (target.exists() or target.is_symlink()):
            new.append(found)
            continue
        # A disk that folds case also finds a folder under another name.
        at = target.lstat()
        there = next(
            (
                held
                for held in layout.subfolders(target.parent)
                if os.path.samestat(held.lstat(), at)
            ),
            target,
        )
        whole = there == target and layout.holds_primary(root, found.name)
        origin = remote_url(target, "origin") if whole else None
        if not fork and origin and is_origin(found.value, origin, cwd, root):
            kept.append(found)
            continue
        command, step = unlisted_step(workspace, there)
        if command is None:
            raise Failure(f"{target} already exists; {step}")
        url = remote_url(there, "origin")
        step = f"; to list it, run `{command}`"
        if fork:
            listed_so = layout.Workspace(root, {there.name: {"remotes": {"origin": url}}})
            if listed_fork(listed_so, found, cwd, rerun):
                step = f"; run `{command}`, then `{rerun}` again"
            else:
                step = rename
        raise Failure(f"{target} already exists, a clone of {url}{step}")
    entries = check_kept(workspace, kept)
    check_misplaced(workspace, new + restoring, cwd, rerun)
    missing = []
    for name in listed:
        primary = layout.path(workspace, name)
        if fork:
            # A run that stopped at a fetch leaves the listed remotes without their refs.
            for remote in git("remote", cwd=primary).splitlines():
                if remote in (config.UPSTREAM, "origin"):
                    fetch_remote(primary, remote)
        elif layout.has_checkout(primary):
            print(f"epc: the workspace lists {name} already, with its checkout {primary}")
        else:
            missing.append(name)
    upstreams = {}
    if fork:
        forks, upstreams = take_forks(new + unforked, cwd, rerun)
        new, mine = forks[: len(new)], forks[len(new) :]
        check_misplaced(workspace, new, cwd, rerun)
        for found in mine:
            remotes = {config.UPSTREAM: upstreams.pop(found.name), "origin": found.value}
            set_remote(workspace, found.name, remotes, rerun)
        for name, url in forked.items():
            set_remote(workspace, name, {config.UPSTREAM: url}, rerun)
            print(f"epc: listed {url} as upstream of {name}")
    listing = {**workspace.repos, **{name: {"remotes": found} for name, found in entries.items()}}
    remotes = {name: {config.UPSTREAM: url} for name, url in upstreams.items()}
    added = clone_all(new, root, cwd, listing, remotes)
    joining = {**entries, **added}
    if joining:
        try:
            add_to_config(root, joining)
        except BaseException:
            for name in added:
                shutil.rmtree(root / layout.PRIMARY / name, ignore_errors=True)
            raise
        several = len({*workspace.repos, *joining}) > 1
        for name in entries:
            target = root / layout.PRIMARY / name
            print(f"epc: kept the clone {target}")
            default = default_branch("origin", cwd=target)
            lines = (
                work_branch_line(target, target, name if several else None, default),
                own_settings_line(name, target, root),
            )
            for line in filter(None, lines):
                print(f"epc: {line}")
        print(f"epc: added {', '.join(joining)} to {root / CONFIG}")
    # Last, so that a URL or a write that fails above leaves the workspace as it was.
    restored, failed = [], []
    for name in missing:
        try:
            failed += restore(workspace, name)
        except Failure as error:
            failed.append(str(error))
            continue
        restored.append(name)
    checked_out = [*joining, *restored]
    try:
        finish_with_peers(root, checked_out, failed)
    finally:
        name_setups(root, checked_out)
    return 0


def check_misplaced(
    workspace: layout.Workspace, wanted: list[Named], cwd: str | Path, rerun: str
) -> None:
    """Refuses to clone a Named of wanted that a misplaced clone has as origin,
    with the steps that list the clone by the name of the Named."""
    for found in wanted:
        keys = url_keys(found.value, cwd)
        for folder, clone in misplaced_clones(workspace).items():
            if clone.key in keys:
                step = clone.step
                if clone.moves and not clone.held:
                    step = move_steps(workspace.root, folder, found.name, clone.url)
                raise Failure(f"{clone.what}; {step}, then `{rerun}` again")


def check_kept(workspace: layout.Workspace, kept: list[Named]) -> dict[str, dict[str, str]]:
    """name -> the remotes to list, of each clone of kept, which is at main/<name> already;
    refuses one as check_clone does."""
    held = {config.origin(entry): name for name, entry in workspace.repos.items()}
    entries = {}
    for found in kept:
        target = workspace.root / layout.PRIMARY / found.name
        remotes = listed_remotes(target)
        check_clone(found.value, target, found.name, remotes["origin"], held)
        held[remotes["origin"]] = found.name
        entries[found.name] = remotes
    return entries
