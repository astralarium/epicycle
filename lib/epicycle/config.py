"""A checkout's and a workspace's `epicycle.json`, and the commands each checkout runs.

Holds the schema of both configs' fields (described in the `bin/epc` header); the kit refuses
a config that breaks it.
"""

import json
import os
import re
import sys
from pathlib import Path

from . import layout

CONFIG = layout.CONFIG

# The repository a hook runs for, as git exports it to hooks; a project command run from a
# hook finds its repository from its working directory instead.
HOOK_GIT_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
                      "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


class ConfigError(Exception):
    """The checkout or its config cannot serve the request; the message says why."""


# The oldest git the kit runs on; DEVELOPMENT.md, Setup, states why.
GIT_FLOOR = (2, 39)


def git_problem():
    """Why the git on PATH falls short of GIT_FLOOR; None where it meets it or its version reads
    as no MAJOR.MINOR."""
    import subprocess
    floor = ".".join(map(str, GIT_FLOOR))
    try:
        run = subprocess.run(["git", "--version"], capture_output=True, text=True, env=project_env())
    except OSError:
        return f"needs git {floor} or later; found no git on PATH"
    found = re.search(r"(\d+)\.(\d+)\S*", run.stdout)
    if found and (int(found[1]), int(found[2])) < GIT_FLOOR:
        return f"needs git {floor} or later; found git {found[0]}"
    return None


def require_git():
    """Refuses a git on PATH below GIT_FLOOR."""
    problem = git_problem()
    if problem:
        raise ConfigError(problem)


def bare_args(cwd):
    """["--git-dir=<cwd>"] where cwd is a git dir itself, a bare repo, which git reads under
    safe.bareRepository=explicit through --git-dir alone; [] for any other folder."""
    folder = Path(cwd)
    if (folder / "HEAD").is_file() and (folder / "objects").is_dir() and not (folder / ".git").exists():
        return [f"--git-dir={folder}"]
    return []


def project_env():
    """The environment for a subprocess: os.environ less the hook's git variables and EPICYCLE_SETUP."""
    return {k: v for k, v in os.environ.items() if k not in HOOK_GIT_VARIABLES and k != IN_SETUP}


def checkout_root(cwd=None):
    """The root of the git checkout holding cwd (default: the current directory)."""
    root = layout.checkout_root(Path(cwd or os.getcwd()))
    if root is None:
        raise ConfigError("not inside a git checkout")
    return root


def non_empty(value):
    return isinstance(value, str) and value.strip() != ""


# The pin `epc install` writes; `bin/epc` checks it.
PIN = ("version", "commit")
# The closed groups of shell commands, run from the checkout root: group -> key -> required
# within its group. check, optional: commit runs on every commit; merge, before a merge, defaults
# to commit. A string check names both. checkout: run around a checkout's life.
GROUPS = {
    "check": {"commit": True, "merge": False},
    "checkout": {"setup": False, "teardown": False, "prune": False},
}


def field_problems(label, value, required):
    """A command field's problems: missing where required, or not a non-empty string."""
    if value is None:
        return [f"{label} is required"] if required else []
    return [] if non_empty(value) else [f"{label} must be a non-empty string"]


def group_problems(data, prefix=""):
    """Each way the check and checkout groups break their schema; labels open with prefix."""
    out = []
    check = data.get("check")
    if check is not None and not non_empty(check) and not isinstance(check, dict):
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
    """Each way the parsed config breaks the schema: unknown fields, check and checkout."""
    known = (*PIN, *GROUPS)
    out = [f"unknown field {key!r}; {CONFIG} holds {', '.join(known)}" for key in data if key not in known]
    return out + group_problems(data)


def no_check(repo, root):
    """The warning of the checkout of repo at root holding no check, naming where its check goes:
    its own epicycle.json, else the workspace's entry for repo."""
    home = f"its {CONFIG}" if (Path(root) / CONFIG).is_file() else f"the workspace's entry for {repo}"
    return f"{repo} holds no check; declare check.commit in {home}"


# Set to 1 for the epc and git commands epc setup runs; mutes the no-check warning.
IN_SETUP = "EPICYCLE_SETUP"


def warn_no_check(prefix, repo, root):
    """Prints the no-check warning of repo at root to stderr after prefix, unless under epc setup."""
    if os.environ.get(IN_SETUP) != "1":
        print(f"{prefix}: warning: {no_check(repo, root)}", file=sys.stderr)


class Config:
    """The commands of a checkout; check_commit and check_merge are None where it holds no check."""

    def __init__(self, data):
        found = problems(data)
        if found:
            raise ConfigError(f"{CONFIG}: " + "; ".join(found))
        check = data.get("check") or {}
        check = {"commit": check} if isinstance(check, str) else check
        self.check_commit = check.get("commit")
        self.check_merge = check.get("merge") or self.check_commit
        self.checkout = dict(data.get("checkout") or {})


class Pairs(dict):
    """A parsed JSON object, keeping each key its text repeats."""

    def __init__(self, pairs):
        super().__init__(pairs)
        keys = [key for key, _ in pairs]
        self.repeated = sorted({key for key in keys if keys.count(key) > 1})


def read(root):
    """The config's text and its parsed JSON, each object a Pairs."""
    path = Path(root) / CONFIG
    if not path.is_file():
        raise ConfigError(f"{CONFIG} is missing at {root}")
    try:
        text = path.read_text(encoding="utf-8")
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")
    return text, parse(text)


def parse(text):
    """The parsed JSON of a config's text, each object a Pairs."""
    try:
        return json.loads(text, object_pairs_hook=Pairs)
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")


def as_object(data):
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG} must be a JSON object")
    return data


def read_object(root):
    return as_object(read(root)[1])


def load(root):
    return Config(read_object(root))


def loads(text):
    """The Config of a config's text."""
    return Config(as_object(parse(text)))


# The workspace config's fields: repos, name -> entry, the workspace's pin, agent (its agents' app) and models (its model overrides).
WORKSPACE_FIELDS = ("repos", *PIN, "agent", "models")
# An agents' app entry: app, its ID; key, its private key's path.
AGENT_FIELDS = ("app", "key")
AGENT_SHAPE = '{"app": <ID>, "key": <path>}'


def agent_problems(entry, prefix="agent."):
    """Each way an agents' app entry breaks its schema; labels open with prefix."""
    if not isinstance(entry, dict):
        label = prefix.rstrip(".") or "the agents' app"
        return [f"{label} must be an object: {AGENT_SHAPE}"]
    out = [f"unknown field '{prefix}{key}'; {AGENT_SHAPE} holds app and key" for key in entry
           if key not in AGENT_FIELDS]
    app = entry.get("app")
    if app is None:
        out.append(f"{prefix}app is required: {AGENT_SHAPE}")
    elif isinstance(app, bool) or not isinstance(app, int) or app < 1:
        out.append(f"{prefix}app must be the app's ID, a positive integer")
    if entry.get("key") is None:
        out.append(f"{prefix}key is required: {AGENT_SHAPE}")
    return out + field_problems(f"{prefix}key", entry.get("key"), False)


# A repos entry: remotes, remote name -> URL, origin required; check and checkout for a repo
# without its own config.
REPO_FIELDS = ("remotes", *GROUPS)
# The remote naming the repo origin forks.
UPSTREAM = "upstream"
REPOS_SHAPE = "repos must be an object, repo name to its entry"
REPO_NAME = re.compile(layout.REPO_PATTERN)
REPO_NAME_RULE = "letters, digits, ., _ and -, opening with neither . nor -"


def names_repo_folder(name):
    return bool(REPO_NAME.fullmatch(name))


def origin(entry):
    """The origin URL of a repos entry."""
    return entry["remotes"]["origin"]


def upstream(entry):
    """The URL of the repo a repos entry's origin forks; None for an entry listing no upstream."""
    return entry["remotes"].get(UPSTREAM)


def repo_problems(name, entry):
    """Each way a repos entry breaks its schema: its name, its fields, its remotes and groups."""
    if not names_repo_folder(name):
        return [f"repos holds {name!r}, which names no repo folder: {REPO_NAME_RULE}"]
    if not isinstance(entry, dict):
        return [f"repos.{name} must be an object holding remotes, [check] and [checkout]"]
    out = [f"unknown field 'repos.{name}.{key}'; a repos entry holds {', '.join(REPO_FIELDS)}"
           for key in entry if key not in REPO_FIELDS]
    remotes = entry.get("remotes")
    if not isinstance(remotes, dict):
        out.append(f"repos.{name}.remotes.origin is required: remotes maps each remote's name to its URL")
    else:
        out += field_problems(f"repos.{name}.remotes.origin", remotes.get("origin"), True)
        out += [problem for remote, url in remotes.items() if remote != "origin"
                for problem in field_problems(f"repos.{name}.remotes.{remote}", url, True)]
    return out + group_problems(entry, f"repos.{name}.")


def shared_problems(repos):
    """Each pair of repos two entries cannot both hold: names equal ignoring case, one origin."""
    out, names, origins = [], {}, {}
    for name, entry in repos.items():
        twin = names.setdefault(name.lower(), name)
        if twin != name:
            out.append(f"repos holds {twin} and {name}, one name ignoring case")
        remotes = entry.get("remotes") if isinstance(entry, dict) else None
        url = remotes.get("origin") if isinstance(remotes, dict) else None
        if non_empty(url):
            held = origins.setdefault(url, name)
            if held != name:
                out.append(f"repos {held} and {name} share the origin {url}")
    return out


# The model sizes from the fastest, lowest-cost model to the most capable.
SIZES = ("sm", "md", "lg", "xl")
# Each harness's built-in model table, size -> model; a size left out runs the harness's default model.
BUILT_IN_MODELS = {"claude": {"sm": "haiku", "md": "sonnet", "lg": "opus", "xl": "fable"}, "codex": {}}
MODELS_SHAPE = '{"claude": {"lg": "<model>"}}'


def models_problems(entry, prefix="models"):
    """Each way a models field breaks its schema: an object of the harnesses claude and codex, each an
    object of sizes sm, md, lg and xl, each a model name with no whitespace."""
    if not isinstance(entry, dict):
        return [f"{prefix} must be an object of harness to size to model: {MODELS_SHAPE}"]
    out = []
    for harness, sizes in entry.items():
        if harness not in BUILT_IN_MODELS:
            out.append(f"unknown field '{prefix}.{harness}'; {prefix} holds {', '.join(BUILT_IN_MODELS)}")
        elif not isinstance(sizes, dict):
            out.append(f"{prefix}.{harness} must be an object of size to model: {MODELS_SHAPE}")
        else:
            for size, model in sizes.items():
                label = f"{prefix}.{harness}.{size}"
                if size not in SIZES:
                    out.append(f"unknown field '{label}'; {prefix}.{harness} holds {', '.join(SIZES)}")
                elif not isinstance(model, str) or not model or re.search(r"\s", model):
                    out.append(f"{label} must be a model name, a non-empty string with no whitespace")
    return out


def resolved_models(harness, data):
    """The model table of harness, size -> model in scale order: its built-in table, each override of the
    workspace config data in place of its size's model."""
    found = {**BUILT_IN_MODELS.get(harness, {}), **((data.get("models") or {}).get(harness) or {})}
    return {size: found[size] for size in SIZES if size in found}


def workspace_problems(data):
    """Each way the parsed workspace config breaks its schema."""
    out = [f"unknown field {key!r}; the workspace's {CONFIG} holds {', '.join(WORKSPACE_FIELDS)}"
           for key in data if key not in WORKSPACE_FIELDS]
    for key in PIN:
        out += field_problems(key, data.get(key), False)
    if data.get("commit") is not None:
        if data.get("version") is None:
            out.append("commit takes the version it belongs to")
        elif data.get("version") == layout.MAIN:
            out.append(f"version {layout.MAIN} runs the kit's primary checkout and takes no commit")
    if "agent" in data:
        out += agent_problems(data["agent"])
    if "models" in data:
        out += models_problems(data["models"])
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return out + [REPOS_SHAPE]
    out += [f"repos holds {name} more than once" for name in getattr(repos, "repeated", ())]
    for name, entry in repos.items():
        out += repo_problems(name, entry)
    return out + shared_problems(repos)


def load_workspace(root):
    """The layout.Workspace at root, its config checked against the schema."""
    data = read_object(root)
    found = workspace_problems(data)
    if found:
        raise ConfigError(f"{Path(root) / CONFIG}: " + "; ".join(found))
    return layout.Workspace(root, {name: dict(entry) for name, entry in data["repos"].items()},
                            data.get("version"), data.get("commit"))


def checkout_commands(workspace, repo, root):
    """The Config a checkout of repo at root runs: its own epicycle.json, else the workspace's
    entry for repo."""
    if (Path(root) / CONFIG).is_file():
        return load(root)
    if repo not in workspace.repos:
        raise ConfigError(f"the workspace's {CONFIG} holds no repo {repo!r}")
    entry = workspace.repos[repo]
    return Config({group: entry[group] for group in GROUPS if group in entry})


def nesting(text, at):
    """How many JSON objects and arrays enclose position at of text, strings aside."""
    depth, quoted, escaped = 0, False, False
    for char in text[:at]:
        if quoted:
            escaped, quoted = (False, True) if escaped else (char == "\\", char != '"')
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
    return depth


def pinned_text(text, config, version, commit):
    """The config text with the pin set, keeping the project's layout where it can."""
    want = dict(config, version=version, commit=commit)
    edited, missing = text, []
    for key, value in (("version", version), ("commit", commit)):
        pattern = re.compile(rf'("{key}"\s*:\s*)"[^"\\]*"')
        top = next((m for m in pattern.finditer(edited) if nesting(edited, m.start()) == 1), None)
        if top:
            edited = edited[:top.start()] + top.group(1) + json.dumps(value) + edited[top.end():]
        else:
            missing.append(f'"{key}": {json.dumps(value)},')
    # Missing keys open the object, each followed by the space before its first key.
    opening = re.match(r"\s*\{(\s*)", edited)
    if missing and opening:
        space = opening.group(1) or " "
        edited = edited[:opening.end()] + "".join(pin + space for pin in missing) + edited[opening.end():]
    try:
        if json.loads(edited) == want:
            return edited
    except ValueError:
        pass
    ordered = {"version": version, "commit": commit, **want}
    return json.dumps(ordered, indent=2) + "\n"
