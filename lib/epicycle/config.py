"""The checkout and its `epicycle.json`, as the hooks and the commit checker read them.

Holds the schema of check, checkout, scopes, lfs and protected (fields: the `bin/epc` header);
the hooks refuse a config that breaks it.
"""

import json
import os
import re
import subprocess
from pathlib import Path

CONFIG = "epicycle.json"
# A commit scope: the characters package and directory names use.
SCOPE = r"[A-Za-z0-9._-]+"
SCOPE_WORDS = "letters, digits, `.`, `_` and `-`"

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


def non_empty_list(value):
    return isinstance(value, list) and all(non_empty(v) for v in value)


def is_branch(name):
    """Whether git takes `name` as a branch name; a full ref name (`refs/...`) fails."""
    return isinstance(name, str) and "\0" not in name and not name.startswith(("-", "refs/")) and \
        name != "HEAD" and \
        subprocess.run(["git", "check-ref-format", f"refs/heads/{name}"], capture_output=True).returncode == 0


# A field's kind: its test and the words naming it.
STRING = (non_empty, "a non-empty string")
STRINGS = (non_empty_list, "a list of non-empty strings")
FLAG = (lambda value: isinstance(value, bool), "true or false")
BRANCHES = (lambda value: isinstance(value, list) and all(is_branch(v) for v in value),
            "a list of branch names: `main` for refs/heads/main")

# The fields the hooks serve: section -> field -> (kind, required), and top-level fields.
SECTIONS = {
    "scopes": {"list": (STRINGS, True), "command": (STRING, False)},
}
FIELDS = {"lfs": (FLAG, True), "protected": (BRANCHES, False)}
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
}


def field_problems(label, value, kind, required):
    if value is None:
        return [f"{label} is required"] if required else []
    valid, name = kind
    return [] if valid(value) else [f"{label} must be {name}"]


def group_problems(data):
    """Each way the check and checkout groups break their schema."""
    out = []
    check = data.get("check")
    if check is None:
        out.append("check.commit is required")
    elif not non_empty(check) and not isinstance(check, dict):
        out.append("check must be a command or an object holding commit and [merge]")
    checkout = data.get("checkout")
    if checkout is not None and not isinstance(checkout, dict):
        out.append("checkout must be an object holding [setup], [teardown] and [prune]")
    for group, keys in GROUPS.items():
        value = data.get(group)
        if not isinstance(value, dict):
            continue
        known = ", ".join(keys)
        out += [f"unknown field '{group}.{k}'; {group} holds {known}" for k in value if k not in keys]
        for key, required in keys.items():
            out += field_problems(f"{group}.{key}", value.get(key), STRING, required)
    return out


def problems(data):
    """Each way the parsed config breaks the schema of the fields the hooks serve."""
    out = [f"{key} is removed; {home}" for key, home in REMOVED.items() if key in data]
    out += group_problems(data)
    for key, fields in SECTIONS.items():
        section = data.get(key)
        if section is None:
            out.append(f"{key} is required")
        elif not isinstance(section, dict):
            out.append(f"{key} must be an object")
        else:
            for name, (kind, required) in fields.items():
                out += field_problems(f"{key}.{name}", section.get(name), kind, required)
    for key, (kind, required) in FIELDS.items():
        out += field_problems(key, data.get(key), kind, required)
    scopes = data.get("scopes")
    listed = scopes.get("list") if isinstance(scopes, dict) else None
    if non_empty_list(listed):
        out += [f"scopes.list: {scope_problem(scope)}" for scope in listed if not is_scope(scope)]
    return out


def is_scope(name):
    return re.fullmatch(SCOPE, name) is not None


def scope_problem(name):
    return f"`{name}` is not a scope: a scope holds {SCOPE_WORDS}"


class Config:
    def __init__(self, data):
        found = problems(data)
        if found:
            raise ConfigError(f"{CONFIG}: " + "; ".join(found))
        check, scopes = data["check"], data["scopes"]
        check = {"commit": check} if isinstance(check, str) else check
        self.check_commit = check["commit"]
        self.check_merge = check.get("merge") or check["commit"]
        self.checkout = dict(data.get("checkout") or {})
        self.scope_list = scopes["list"]
        self.scope_command = scopes.get("command")
        self.lfs = data["lfs"]
        self.protected = data.get("protected") or []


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


def load(root):
    data = read(root)[1]
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG} must be a JSON object")
    return Config(data)
