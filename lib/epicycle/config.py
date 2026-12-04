"""A checkout's and a workspace's `epicycle.json`, and the commands each checkout runs.

Holds the schema of both configs' fields (described in the `bin/epc` header); the kit refuses
a config that breaks it.
"""

import json
import os
import subprocess
from pathlib import Path

CONFIG = "epicycle.json"

# The repository a hook runs for, as git exports it to hooks; a project command run from a
# hook finds its repository from its working directory instead.
HOOK_GIT_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
                      "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


class ConfigError(Exception):
    """The checkout or its config cannot serve the request; the message says why."""


def project_env():
    """The environment for a project command run from a hook."""
    return {k: v for k, v in os.environ.items() if k not in HOOK_GIT_VARIABLES}


def checkout_root(cwd=None):
    run = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True)
    if run.returncode != 0 or not run.stdout.strip():
        raise ConfigError("not inside a git checkout")
    return Path(run.stdout.strip())


def non_empty(value):
    return isinstance(value, str) and value.strip() != ""


# The pin `epc install` writes; `bin/epc` checks it.
PIN = ("version", "commit")
# The closed groups of shell commands, run from the checkout root: group -> key -> required.
# check: commit runs on every commit; merge, before a merge, defaults to commit. A string
# check names both. checkout: run around a checkout's life.
GROUPS = {
    "check": {"commit": True, "merge": False},
    "checkout": {"setup": False, "teardown": False, "prune": False},
}
# Removed field -> where its value lives now.
REMOVED = {
    "gate": 'check.commit holds its command (`"check": "<command>"`); a gate.directory becomes '
            '`cd <directory> && <command>`; gate.skip goes',
    "skills": "install takes every skill of the kit; delete the field",
    "agents": "install takes every agent of the kit; delete the field",
    "scopes": "a commit scope is free-form; the project's AGENTS.md describes its scopes; delete the field "
              "and any scopes command script",
    "lfs": "Git LFS is on where a tracked .gitattributes sets filter=lfs; delete the field",
    "protected": "pre-push refuses every update of the remote's default branch; delete the field",
}


def field_problems(label, value, required):
    """A command field's problems: missing where required, or not a non-empty string."""
    if value is None:
        return [f"{label} is required"] if required else []
    return [] if non_empty(value) else [f"{label} must be a non-empty string"]


def group_problems(data, prefix="", check_required=True):
    """Each way the check and checkout groups break their schema; labels open with prefix."""
    out = []
    check = data.get("check")
    if check is None:
        out += [f"{prefix}check.commit is required"] if check_required else []
    elif not non_empty(check) and not isinstance(check, dict):
        out.append(f"{prefix}check must be a command or an object holding commit and [merge]")
    checkout = data.get("checkout")
    if checkout is not None and not isinstance(checkout, dict):
        out.append(f"{prefix}checkout must be an object holding [setup], [teardown] and [prune]")
    for group, keys in GROUPS.items():
        value = data.get(group)
        if not isinstance(value, dict):
            continue
        known = ", ".join(keys)
        out += [f"unknown field '{prefix}{group}.{k}'; {group} holds {known}" for k in value if k not in keys]
        for key, required in keys.items():
            out += field_problems(f"{prefix}{group}.{key}", value.get(key), required)
    return out


def problems(data):
    """Each way the parsed config breaks the schema: unknown and removed fields, check and checkout."""
    known = (*PIN, *GROUPS)
    out = [f"unknown field {key!r}; {CONFIG} holds {', '.join(known)}" for key in data
           if key not in known and key not in REMOVED]
    out += [f"{key} is removed; {home}" for key, home in REMOVED.items() if key in data]
    return out + group_problems(data)


class Config:
    def __init__(self, data):
        found = problems(data)
        if found:
            raise ConfigError(f"{CONFIG}: " + "; ".join(found))
        check = data["check"]
        check = {"commit": check} if isinstance(check, str) else check
        self.check_commit = check["commit"]
        self.check_merge = check.get("merge") or check["commit"]
        self.checkout = dict(data.get("checkout") or {})


def read(root):
    """The config's text and its parsed JSON."""
    path = Path(root) / CONFIG
    if not path.is_file():
        raise ConfigError(f"{CONFIG} is missing at {root}")
    try:
        text = path.read_text(encoding="utf-8")
        return text, json.loads(text)
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")


def read_object(root):
    data = read(root)[1]
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG} must be a JSON object")
    return data


def load(root):
    return Config(read_object(root))


# The workspace config's fields: repos, name -> entry, and the workspace's pin.
WORKSPACE_FIELDS = ("repos", *PIN)
# A repos entry: origin, the URL, required; check and checkout for a repo without its own config.
REPO_FIELDS = ("origin", *GROUPS)
REPOS_SHAPE = "repos must be a non-empty object, repo name to its entry"
# A folder name the layout keeps for the workspace's local notes.
RESERVED = ".plans"


def repo_problems(name, entry):
    """Each way a repos entry breaks its schema: its name, its fields, its origin and groups."""
    if name == "" or name.startswith(".") or "/" in name or "\\" in name:
        return [f"repos holds {name!r}, which names no repo folder"]
    if not isinstance(entry, dict):
        return [f"repos.{name} must be an object holding origin, [check] and [checkout]"]
    out = [f"unknown field 'repos.{name}.{key}'; a repos entry holds {', '.join(REPO_FIELDS)}"
           for key in entry if key not in REPO_FIELDS]
    out += field_problems(f"repos.{name}.origin", entry.get("origin"), True)
    return out + group_problems(entry, f"repos.{name}.", check_required=False)


def workspace_problems(data):
    """Each way the parsed workspace config breaks its schema."""
    out = [f"unknown field {key!r}; the workspace's {CONFIG} holds {', '.join(WORKSPACE_FIELDS)}"
           for key in data if key not in WORKSPACE_FIELDS]
    repos = data.get("repos")
    if not isinstance(repos, dict) or not repos:
        return out + [REPOS_SHAPE]
    for name, entry in repos.items():
        out += repo_problems(name, entry)
    return out


class Workspace:
    """A workspace: its root folder and its config."""

    def __init__(self, root, data):
        found = workspace_problems(data)
        if found:
            raise ConfigError(f"{Path(root) / CONFIG}: " + "; ".join(found))
        self.root = Path(root)
        self.repos = {name: dict(entry) for name, entry in data["repos"].items()}
        self.version = data.get("version")
        self.commit = data.get("commit")


def workspace_repos(folder):
    """The repos of folder's epicycle.json; None where it holds none. A config there that fails
    to parse, or whose repos breaks its shape, is refused."""
    path = Path(folder) / CONFIG
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must be a JSON object")
    if "repos" not in data:
        return None
    if not isinstance(data["repos"], dict) or not data["repos"]:
        raise ConfigError(f"{path}: {REPOS_SHAPE}")
    return data["repos"]


def load_workspace(root):
    return Workspace(root, read_object(root))


def checkout_commands(workspace, repo, root):
    """The Config a checkout of repo at root runs: its own epicycle.json, else the workspace's
    entry for repo; None where neither holds a check, as the repo serves as a peer alone."""
    if (Path(root) / CONFIG).is_file():
        return load(root)
    if repo not in workspace.repos:
        raise ConfigError(f"the workspace's {CONFIG} holds no repo {repo!r}")
    entry = workspace.repos[repo]
    if "check" not in entry:
        return None
    return Config({group: entry[group] for group in GROUPS if group in entry})
