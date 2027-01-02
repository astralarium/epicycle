"""Builds a workspace around its primary checkouts and keeps its config and harness."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Literal
from typing import overload

from . import config
from . import environment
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
from .git import worktree_entries

CONFIG = layout.CONFIG
# Origin has a ref here for each send, named by it, at the commit of the feature it sent.
SENT = "refs/epicycle/sent/"


def repo_name(url: str) -> str:
    name = re.sub(r"/+\.git/*$", "", url.rstrip("/"))
    name = re.split(r"[/:]", name)[-1]
    name = name[: -len(".git")] if name.endswith(".git") else name
    if not config.names_repo_folder(name):
        raise Failure(
            f"the repo name {name!r} from {url} is not a valid folder name: {config.REPO_NAME_RULE}"
        )
    return name


def remote_url(checkout: str | Path, remote: str) -> str | None:
    """layout.listed_url of the remote of checkout; None where it has no such remote with a URL."""
    # For a remote without a URL, `git remote get-url` prints the remote's name.
    if not read_git("config", "--get", f"remote.{remote}.url", cwd=checkout):
        return None
    url = read_git("remote", "get-url", remote, cwd=checkout)
    return layout.listed_url(checkout, url) if url else url


def listed_remotes(checkout: str | Path) -> dict[str, str]:
    """remote -> layout.listed_url of each remote of checkout that has a fetch URL, origin first."""
    urls = hooks.fetch_urls(checkout)
    return {
        name: layout.listed_url(checkout, urls[name])
        for name in sorted(urls, key=lambda name: name != "origin")
    }


def origin_command(checkout: str | Path) -> str:
    """The command that gives checkout, which has no origin, one."""
    # git refuses to add a name that the clone's own config has without a URL.
    own = ("config", "--local", "--get-regexp", r"^remote\.origin\.")
    verb = "set-url" if read_git(*own, cwd=checkout) else "add"
    return f"git -C {shlex.quote(str(checkout))} remote {verb} origin <url>"


def worktree_move(folder: Path, sub: Path) -> str | None:
    """The step that moves the linked worktree sub out of folder; None where sub is none."""
    gitdir = layout.gitdir_of(sub)
    if gitdir is None or not layout.is_linked(gitdir):
        return None
    common = layout.common_dir(gitdir)
    repo = common.parent if common.name == ".git" else common
    return (
        f"run `git -C {shlex.quote(str(repo))} worktree move {shlex.quote(str(sub))} <new path>`, "
        f"with <new path> outside {folder}"
    )


def mend_worktrees(folder: Path, place: str) -> str | None:
    """The command that mends the linked worktrees of the repo at folder once it is at place;
    None where it has none."""
    if not ((folder / ".git").exists() or is_bare(folder)):
        return None
    try:
        linked = worktree_entries(folder)[1:]
    except Failure:
        return None
    return f"`git -C {place} worktree repair <path of each worktree>`" if linked else None


def move_out(folder: Path) -> str:
    """The step that takes folder out of main/, and a clone out of the workspace."""
    at = folder.parent
    if not folder.is_symlink() and (folder / ".git").is_dir() and not layout.is_home(at.parent):
        at = at.parent
    step = f"move it out of {at}"
    mend = None if folder.is_symlink() else mend_worktrees(folder, "<its new path>")
    return f"{step}, then run {mend}" if mend else step


def not_primary(folder: Path) -> tuple[str, str]:
    """(what folder is, the step that frees its place), for a folder of main/
    that is not a primary checkout of its own."""
    if folder.is_symlink():
        return "is a link", move_out(folder)
    if move := worktree_move(folder.parent, folder):
        return "is a linked worktree", move
    if (folder / ".git").is_file():
        return "has a .git file in place of a folder", move_out(folder)
    return "is not a git checkout", move_out(folder)


def blocked_primary(primary: Path, repo: str) -> str | None:
    """The line on what is at primary in place of the checkout of repo, and the step to take;
    None where the checkout is there or nothing is."""
    if layout.has_checkout(primary) or not (primary.exists() or primary.is_symlink()):
        return None
    what, step = not_primary(primary)
    return f"the primary checkout of {repo} is missing: {primary} {what}; {step}"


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
    local = Path(cwd) / os.path.expanduser(url)
    return str(local.resolve()) if layout.is_relative_path(url) or local.exists() else url


def url_keys(url: str, cwd: str | Path) -> set[str]:
    """url_key of url as typed in cwd, and as git's insteadOf rewrites it."""
    return {url_key(u, cwd) for u in (url, read_git("ls-remote", "--get-url", url, cwd=cwd) or url)}


def same_origin(url: str, origin: str, cwd: str | Path) -> bool:
    """url, as typed in cwd, names the repo of origin, a URL git or the config holds:
    as typed, or as git's insteadOf rewrites it."""
    held = url_key(origin, cwd)
    return url_key(url, cwd) == held or held in url_keys(url, cwd)


def write_config(
    root: str | Path, repos: dict[str, dict[str, str]], user: str | None = None
) -> bool:
    """Writes the workspace's epicycle.json at root: user, the user's GitHub login, where given,
    and repos, name -> its remotes, remote name -> URL.
    A config in place is kept; returns whether it wrote one, which it prints."""
    path = Path(root) / CONFIG
    listed = {name: {"remotes": remotes} for name, remotes in repos.items()}
    data = {**({config.USER.name: user} if user else {}), "repos": listed}
    with harness.alone_where_possible(root):
        if path.exists():
            return False
        layout.write_whole(path, json.dumps(data, indent=2) + "\n")
    named = (
        f'; it names {user} as "{config.USER.name}"; '
        "if that is not the user's GitHub login, correct it there"
    )
    print(f"epc: wrote {path}{named if user else ''}")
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
        run = subprocess.run(
            command,
            shell=True,
            cwd=root,
            env=config.project_env(),
            stdin=subprocess.DEVNULL,
            stdout=2,
        )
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


# Under a workspace's root: the folders of removed worktrees until they are deleted.
REMOVED = f"{layout.LOCAL}/removed"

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
    remotes = hooks.remote_urls(checkout)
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
            if layout.has_checkout(primary):
                try:
                    hooks.write_entries(primary)
                except Failure as error:
                    failed.append(f"cannot write the hooks of {primary}: {error}; run `epc sync`")
    return failed


def finish(root: str | Path) -> int:
    """Completes the workspace at root around its primary checkouts:
    writes the kit's hooks to each primary's git config (write_hooks), writes the harness,
    and makes origin gh's default repo in each present primary;
    what failed raises Failure once every step has run."""
    workspace = config.load_workspace(Path(root).resolve())
    if config.read_object(workspace.root).get(config.USER.name) is None:
        print(f"epc: {config.no_user(workspace.root)}")
    primaries = {
        repo: layout.path(workspace, repo)
        for repo in workspace.repos
        if layout.has_checkout(layout.path(workspace, repo))
    }
    failed = write_hooks(workspace)
    try:
        harness.write(workspace.root)
    except (config.ConfigError, layout.LayoutError) as error:
        failed.append(f"the harness: {error}")
    for primary in primaries.values():
        try:
            set_gh_default(primary)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    if len(primaries) == len(workspace.repos):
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


def named_spec(name: str, url: str) -> Named:
    """The argument of `epc repo add` that names the repo of url as name."""
    url = layout.bare_url(url)
    try:
        own = repo_name(url)
    except Failure:
        own = None
    return Named(url if own == name else f"{name}={url}", name, url)


def add_command(specs: list[Named], fork: bool) -> str:
    """The `epc repo add` of specs, as a message names it."""
    flags = ["--fork"] if fork else []
    return shlex.join(["epc", "repo", "add", *flags, *(found.given for found in specs)])


def restore_command(ws: layout.Workspace, names: Iterable[str]) -> str:
    """The command that clones the missing checkouts of the listed repos names:
    an agent's `epc sync` only names them, since the user is asked before a repo is cloned.
    Where an entry has no origin, it is `epc sync`, which says what is wrong with the config."""
    urls = {name: config.entry_origin(ws.repos[name]) for name in names}
    if not environment.agent_session() or not all(urls.values()):
        return "epc sync"
    return add_command([named_spec(name, url) for name, url in urls.items() if url], False)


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
    to_user: the line speaks to the user."""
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


def set_aside(root: Path, folder: Path) -> None:
    """Takes folder, of a removed worktree, out of its place in one step,
    for delete_removed to delete. A folder that is gone is no error."""
    if not os.path.lexists(folder):
        return  # Linux says of a missing folder on another disk that it cannot be moved
    removed = root / REMOVED
    removed.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        folder.rename(tempfile.mkdtemp(dir=removed))


def delete_removed(root: Path) -> None:
    """Deletes each folder that set_aside took, those of a run that was killed too."""
    for folder in layout.subfolders(root / REMOVED):
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            report_stuck(folder)


@functools.lru_cache(maxsize=None)
def report_stuck(folder: Path) -> None:
    """Prints once for each folder: a run sweeps after each of its removals."""
    print(f"epc: cannot delete {folder}, a removed worktree; ask the user to delete it")


def keep_sends(primary: str | Path) -> None:
    """Has every fetch of origin and every push to it keep the records of the sends (SENT)
    in primary, and fetches those there are. For a repo with an upstream."""
    refs = f"+{SENT}*:{SENT}*"
    held = read_git("config", "--get-all", "remote.origin.fetch", cwd=primary) or ""
    if refs not in held.splitlines():
        git("config", "--add", "remote.origin.fetch", refs, cwd=primary)
        git("fetch", "--quiet", "--no-tags", "origin", refs, cwd=primary)


def clone_into(url: str, path: str | Path, cwd: str | Path, *options: str) -> str:
    """Clones url into path, in a folder that the caller removes,
    and returns its origin as git reads it."""
    git("clone", "-q", *options, "--", url, str(path), cwd=cwd)
    return git("remote", "get-url", "origin", cwd=path)


def cannot_join(name: str, url: str, why: object) -> Failure:
    return Failure(f"the repo {name} from {url} cannot join the workspace: {why}")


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
    moves = []
    if rest := [entry for entry in found if entry != harness.CLAUDE_SETTINGS]:
        named = " and ".join([", ".join(rest[:-1]), rest[-1]] if rest[1:] else rest)
        moves.append(f"{named} to {root}")
    if harness.CLAUDE_SETTINGS in found:
        # The workspace's settings.json is epc's.
        moves.append(f"{harness.CLAUDE_SETTINGS} to {root}/{harness.LOCAL_SETTINGS}")
    return (
        f"move what the workspace needs from {name}'s {', and '.join(moves)}: "
        f"sessions in the workspace do not load {'them' if found[1:] else 'it'}"
    )
