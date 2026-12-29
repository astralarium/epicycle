"""Builds a workspace around its primary checkouts and keeps its config and harness."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Collection
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal
from typing import overload

from . import config
from . import harness
from . import hooks
from . import layout
from . import lock
from . import style
from .git import Failure
from .git import branch_config
from .git import git
from .git import has_ref
from .git import is_bare
from .git import read_git

if TYPE_CHECKING:
    from . import provider


CONFIG = layout.CONFIG
# Origin has a ref here for each send, named by it, at the commit of the feature it sent.
SENT = "refs/epicycle/sent/"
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
            f"the repo name {name!r} from {url} is not a valid folder name: {config.REPO_NAME_RULE}"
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


def write_config(root: str | Path, repos: dict[str, dict[str, str]]) -> bool:
    """Writes the workspace's epicycle.json at root: repos, name -> its remotes, remote name -> URL.
    A config in place is kept; returns whether it wrote one."""
    path = Path(root) / CONFIG
    data = {"repos": {name: {"remotes": remotes} for name, remotes in repos.items()}}
    with harness.alone_where_possible(root):
        if path.exists():
            return False
        layout.write_whole(path, json.dumps(data, indent=2) + "\n")
    return True


def run_checkout(
    workspace: layout.Workspace, repo: str, root: str | Path, key: str
) -> config.Config:
    """Runs checkout.<key> of the checkout of repo at root, from root; returns the Config it read.
    Prints the command on one line of stderr before it starts.
    A non-zero exit, or a config the kit refuses, raises Failure naming the checkout."""
    try:
        commands = config.checkout_commands(workspace, repo, root)
    except config.ConfigError as error:
        raise Failure(f"cannot run checkout.{key} in {root}: {error}") from None
    run_command(commands, root, key)
    return commands


def run_command(commands: config.Config, root: str | Path, key: str) -> None:
    """Runs checkout.<key> of commands from root, as run_checkout does."""
    command = commands.checkout.get(key)
    if command:
        assert not lock.holds_any(), f"{command} would run under the locks {lock.HELD}"
        said = style.escaped(command)
        print(f"epc: running checkout.{key} of {root}: {said}", file=sys.stderr, flush=True)
        # epc's stdout holds its own lines alone, which the autopilot reads.
        run = subprocess.run(command, shell=True, cwd=root, env=config.project_env(), stdout=2)
        if run.returncode != 0:
            raise Failure(f"checkout.{key} exited {run.returncode} in {root}: {said}")


def setup(workspace: layout.Workspace, repo: str, root: str | Path) -> config.Config:
    return run_checkout(workspace, repo, root, "setup")


def teardown(workspace: layout.Workspace, repo: str, root: str | Path) -> None:
    """Runs the checkout.teardown of the checkout of repo at root, from root;
    a folder gone skips it, and so does a config the kit refuses, which a line on stderr names.
    A config that needs a newer epc, which can run the teardown, raises Failure."""
    if not Path(root).is_dir():
        return
    refused = config.checkout_too_new(root)
    if refused:
        raise Failure(refused)
    try:
        commands = config.checkout_commands(workspace, repo, root)
    except config.ConfigError as error:
        said = f"epc: did not run checkout.teardown in {root}: {error}"
        print(said, file=sys.stderr, flush=True)
        return
    run_command(commands, root, "teardown")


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
    steps = ", then ".join(f"`{command}`" for command in fix)
    return f"gh's default repo is {named}, and agents work in origin; run {steps}"


def write_hooks(workspace: layout.Workspace) -> list[str]:
    """Writes the kit's hooks to the git config of each present primary; returns the failures."""
    failed = []
    with harness.alone_where_possible(workspace.root):
        for repo in workspace.repos:
            primary = layout.path(workspace, repo)
            if (primary / ".git").exists():
                try:
                    hooks.write_entries(primary)
                except Failure as error:
                    failed.append(f"cannot write the hooks of {primary}: {error}; run `epc sync`")
    return failed


def finish(root: str | Path, repos: Collection[str], rerun: str | None = None) -> int:
    """Completes the workspace at root around its primary checkouts:
    writes the kit's hooks to each primary's git config (write_hooks), writes the harness,
    makes origin gh's default repo in each present primary,
    and runs the setup of those in repos;
    what failed raises Failure once every setup has run.
    rerun: the command that runs the setups again, which the Failure of a setup names."""
    workspace = config.load_workspace(Path(root).resolve())
    if config.read_object(workspace.root).get(config.USER.name) is None:
        print(f"epc: {config.no_user(workspace.root)}")
    primaries = {
        repo: layout.path(workspace, repo)
        for repo in workspace.repos
        if (layout.path(workspace, repo) / ".git").exists()
    }
    failed = write_hooks(workspace)
    setup_failed = False
    try:
        harness.write(workspace.root)
    except (config.ConfigError, layout.LayoutError) as error:
        failed.append(f"the harness: {error}")
    for repo, primary in primaries.items():
        try:
            if repo in repos:
                setup(workspace, repo, primary)
        except Failure as error:
            failed.append(str(error))
            setup_failed = True
        try:
            set_gh_default(primary)
        except Failure as error:
            failed.append(str(error))
    if setup_failed and rerun:
        failed.append(f"fix the setup, then run `{rerun}` again")
    if failed:
        raise Failure("; ".join(failed))
    print(f"epc: the workspace {root} is ready")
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
            raise Failure(
                f"{head!r} is not a valid folder name for a repo: {config.REPO_NAME_RULE}"
            )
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
    root.mkdir(parents=True, exist_ok=True)
    if not write_config(root, {}):
        raise Failure(f"another command made the workspace {root}; run `epc repo add <url>` there")
    print(f"epc: wrote {root / CONFIG}")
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
    if not write_config(root, added):
        found = (
            f"{name}={shlex.quote(remotes[config.UPSTREAM if fork else 'origin'])}"
            for name, remotes in added.items()
        )
        raise Failure(
            f"another command made the workspace {root}; the clones are in {root / layout.PRIMARY}: "
            f"move {', '.join(added)} out of there, then run "
            f"`epc repo add {'--fork ' if fork else ''}{' '.join(found)}` in {root}"
        )
    print(f"epc: wrote {root / CONFIG}")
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


def folder_clash(root: Path, branch: str, folders: Iterable[str]) -> str | None:
    """What branch's folder under root clashes with, or None.
    folders are the other branch folders."""
    parts = branch.split("/")
    for other in sorted(set(folders) - {branch}):
        differing = next(
            (pair for pair in zip(parts, other.split("/")) if pair[0] != pair[1]), None
        )
        # No differing part: one folder holds the other.
        if differing is None or differing[0].lower() == differing[1].lower():
            return f"the folder of the branch {other}"
    path = root
    for part in parts:
        path /= part
        # Behind a symlink the worktree would sit outside its place, or outside the workspace.
        if path.is_symlink():
            return f"the symlink {path}"
        if not path.exists():
            break
        if not path.is_dir():
            return f"the file {path}"
        if (path / ".git").exists():
            return f"the checkout {path}"
        if is_bare(path):
            return f"the bare repo {path}"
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


def start_commit(checkout: str | Path, rev: str, ref: str) -> str:
    """The start commit of a branch at rev, its merge base with ref; rev where git finds none."""
    found = read_git("merge-base", rev, ref, cwd=checkout)
    return found or git("rev-parse", rev, cwd=checkout)


def start_command(primary: str | Path, branch: str, start: str) -> str:
    """The command recording start as branch's start commit, for epc feature start to take it."""
    key = shlex.quote(f"branch.{branch}.{config.START_KEY}")
    return f"git -C {shlex.quote(str(primary))} config {key} {start}"


def hosted(checkout: str | Path) -> bool:
    """Whether a provider serves the origin of checkout, where a feature takes an issue."""
    from . import provider

    return provider.provider(provider.origin_url(checkout))[0] is not None


def feature_starts(
    root: Path, branch: str, checkouts: Mapping[str, str | Path], named: str | None = None
) -> list[str]:
    """The `epc feature start` commands for branch in the workspace at root, for any folder:
    the repos whose feature issue is still to open take --title, in a command of their own.
    checkouts: what --repo names -> a checkout to read; "" in a workspace of one repo.
    named: what the commands call branch, where a step before them renames it."""
    from . import tracking

    out = []
    for title in (tracking.UNTITLED.flags(), []):
        repos = [
            repo
            for repo, at in checkouts.items()
            if bool(title) == (hosted(at) and branch_config(at, branch, config.START_KEY) is None)
        ]
        if repos:
            flag = ["--repo", ",".join(repos)] if any(repos) else []
            words = ["epc", "feature", "start", named or branch, *flag, *title]
            out.append(f"cd {shlex.quote(str(root))} && {tracking.quoted(words)}")
    return out


def switch_steps(checkout: str | Path, primary: Path, default: str) -> list[str]:
    """The commands that put the primary checkout at primary, read in checkout, on default,
    origin's default branch; git switches to no branch that another worktree holds."""
    from . import worktree  # worktree imports this module

    at = f"git -C {shlex.quote(str(primary))} switch"
    if not has_ref(checkout, f"refs/heads/{default}"):
        return [f"{at} --track {shlex.quote(f'origin/{default}')}"]
    steps = [f"{at} {shlex.quote(default)}"]
    held = worktree.checked_out(checkout, default)
    if held:
        # A worktree inside checkout goes along to primary.
        inside = Path(checkout) in Path(held).parents
        held = primary / Path(held).relative_to(checkout) if inside else held
        steps.insert(0, f"git -C {shlex.quote(str(held))} switch --detach")
    return steps


def work_branch_line(
    checkout: str | Path,
    primary: Path,
    repo: str | None,
    default: str | None,
    *,
    to_user: bool = False,
) -> str | None:
    """The user's steps that move the work branch of the primary checkout at primary,
    read in checkout, to its own folder; None for no work branch,
    and for main, which may be a former default branch or hold releases.
    repo: what --repo names, in a workspace of several repos.
    default: origin's default branch.
    to_user: the line speaks to the user, not to an agent."""
    from . import feature  # feature imports this module
    from . import tracking

    held = work_branch(checkout, default)
    if default is None or held is None or held.lower() == layout.PRIMARY:
        return None
    at = f"git -C {shlex.quote(str(primary))}"
    named, commands = held, []
    try:
        feature.check_startable(held, hosted(checkout))
    except (Failure, layout.LayoutError):
        named = tracking.Placeholder("<type>/<slug>")
        # Else the new name tracks origin's branch of the old one until its first push.
        if branch_config(checkout, held, "merge") is not None:
            commands.append(f"{at} branch --unset-upstream {shlex.quote(held)}")
        commands.append(f"{at} branch -m {shlex.quote(held)} {named}")
    if branch_config(checkout, held, config.START_KEY) is None:
        head = f"refs/heads/{held}"
        start = start_commit(checkout, head, f"refs/remotes/origin/{default}")
        commands.append(start_command(primary, named, start))
    # Once the switch is made no command prints these steps again: what start needs comes before it.
    commands += switch_steps(checkout, primary, default)
    commands += feature_starts(primary.parent.parent, held, {repo or "": checkout}, named)
    steps = ", then ".join(f"`{command}`" for command in commands)
    asked = (
        "commit any changes, then run"
        if to_user
        else "ask the user to commit any changes, then to run"
    )
    return f"{primary} is on {held}, not {default}; {asked} {steps}"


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


def keep_sends(primary: str | Path) -> None:
    """Has every fetch of origin and every push to it keep the records of the sends (SENT)
    in primary, and fetches those there are. For a repo with an upstream."""
    refs = f"+{SENT}*:{SENT}*"
    held = read_git("config", "--get-all", "remote.origin.fetch", cwd=primary) or ""
    if refs not in held.splitlines():
        git("config", "--add", "remote.origin.fetch", refs, cwd=primary)
        git("fetch", "--quiet", "--no-tags", "origin", refs, cwd=primary)


def fetch_remote(primary: str | Path, remote: str) -> None:
    """Fetches the branches of the listed remote and sets its HEAD,
    pruning its remote-tracking branches alone, whatever git's settings say of tags and pruning.
    With upstream, origin's fetches keep the sends too."""
    git(
        *("fetch", "--quiet", "--prune", "--no-tags", "--no-recurse-submodules"),
        *("--no-write-fetch-head", "--refmap=", remote, f"+refs/heads/*:refs/remotes/{remote}/*"),
        cwd=primary,
    )
    # A remote with no HEAD of its own leaves none here.
    read_git("remote", "set-head", remote, "--auto", cwd=primary)
    if remote == config.UPSTREAM:
        keep_sends(primary)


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


def clone_into(url: str, path: str | Path, cwd: str | Path, *options: str) -> str:
    """Clones url into path and returns its origin as git reads it.
    A failure leaves no clone."""
    git("clone", "-q", *options, "--", url, str(path), cwd=cwd)
    try:
        return git("remote", "get-url", "origin", cwd=path)
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise


def fork_target(found: Spec) -> tuple[provider.GitHub, str]:
    """(the code host, the owner/repo there) of the upstream URL of the Spec found;
    refuses a URL no host serves."""
    from . import provider

    host, upstream = provider.provider(found.value)
    if host is None:
        raise Failure(f"--fork takes the URL of a repo on GitHub: {found.value}")
    assert upstream is not None
    return host, upstream


def cannot_join(name: str, url: str, why: object) -> Failure:
    return Failure(f"the repo {name} from {url} cannot join the workspace: {why}")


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


def checked_clone(
    url: str,
    path: Path,
    name: str,
    cwd: str | Path,
    *options: str,
) -> None:
    """Clones url into path as the repo name, which the workspace lists;
    a clone that check_clone refuses is removed."""
    origin = clone_into(url, path, cwd, *options)
    try:
        check_clone(url, path, name, origin, {})
    except BaseException:
        shutil.rmtree(path)
        raise


def check_clone(
    url: str,
    path: Path,
    name: str,
    origin: str,
    held: dict[str, str],
) -> None:
    """Refuses the clone of url at path as the repo name:
    one without a commit, one whose own epicycle.json the kit refuses,
    and one whose origin held, origin -> repo name, holds."""
    try:
        if origin in held:
            raise config.ConfigError(
                f"the workspace already has its origin {origin} as {held[origin]}"
            )
        if not has_ref(path, "HEAD"):
            raise config.ConfigError(
                "its default branch has no commit; push a first one, such as a README"
            )
        if (path / CONFIG).is_file():
            config.load(path)
    except config.ConfigError as error:
        raise cannot_join(name, url, error) from None


def own_settings_line(name: str, checkout: Path, root: Path | None) -> str | None:
    """The line on the agent settings of the repo name, in checkout,
    that a session in the workspace at root does not load; None where it has none."""
    found = [".mcp.json"] if (checkout / ".mcp.json").is_file() else []
    folder = checkout / ".claude"
    if folder.is_dir():
        found += [
            f".claude/{entry.name}"
            for entry in sorted(folder.iterdir())
            if entry.name not in ("skills", "agents") and not entry.name.startswith(".")
        ]
    if not found:
        return None
    named = " and ".join([", ".join(found[:-1]), found[-1]] if found[1:] else found)
    return (
        f"move what the workspace needs from {name}'s {named} to {root}: "
        f"sessions in the workspace do not load {'them' if found[1:] else 'it'}"
    )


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
    from . import worktree  # worktree imports this module

    for name in added:
        try:
            worktree.add_peers(root, name)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0
