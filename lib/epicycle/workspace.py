"""Builds a workspace around its primary checkouts: its config and pin, its version folder, and
each repo's shims and setup. `epc clone` builds one from a remote.
"""

import json
import re
import subprocess
from pathlib import Path

from . import config, hooks, launcher, layout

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
    its config pins, writes the shims of each primary holding its own epicycle.json and runs each
    primary's setup. Returns the workspace."""
    workspace = config.load_workspace(root)
    if workspace.version and workspace.version != layout.MAIN:
        launcher.workspace_release(workspace, workspace.version, workspace.commit, releases)
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if (primary / CONFIG).is_file():
            hooks.write_shims(primary)
        setup(workspace, repo, primary)
    return workspace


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
    workspace = lay_out(root, releases)
    pinned = f"{workspace.version} ({launcher.short(workspace.commit)})" if workspace.commit else workspace.version
    print(f"epc: the workspace {root} runs {pinned}")
    return 0
