"""A checkout's and a workspace's `epicycle.json`, and the commands each checkout runs."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

from . import environment
from . import layout
from .layout import managed

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

CONFIG = layout.CONFIG

# The repository variables git exports to hooks; a project command run from a hook
# finds its repository from its working directory.
HOOK_GIT_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


class ConfigError(Exception):
    """The message is the user-facing reason; the command exits 1."""


# The oldest git the kit runs on; DEVELOPMENT.md, Setup, states why.
GIT_FLOOR = (2, 39)


def git_problem() -> str | None:
    """Why the git on PATH falls short of GIT_FLOOR;
    None if it meets the floor or its version has no MAJOR.MINOR."""
    import subprocess

    floor = ".".join(map(str, GIT_FLOOR))
    try:
        run = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, env=project_env()
        )
    except OSError:
        return f"needs git {floor} or later; found no git on PATH"
    found = re.search(r"(\d+)\.(\d+)\S*", run.stdout)
    if found and (int(found[1]), int(found[2])) < GIT_FLOOR:
        return f"needs git {floor} or later; found git {found[0]}"
    return None


def require_git() -> None:
    problem = git_problem()
    if problem:
        raise ConfigError(problem)


def project_env() -> dict[str, str]:
    return environment.copy(without=(*HOOK_GIT_VARIABLES, IN_SETUP))


def checkout_root(cwd: str | Path | None = None) -> Path:
    root = layout.checkout_root(Path(cwd or os.getcwd()))
    if root is None:
        raise ConfigError("not inside a git checkout")
    return root


def non_empty(value: object) -> bool:
    return isinstance(value, str) and value.strip() != ""


REQUIRED = "required"
OPTIONAL = "optional"
PINNED = "pinned"
UPSTREAM = "upstream"


class Field:
    """One config field: its need (required, optional or pinned) and its nested fields.
    A map level is named by its placeholder, `names` the names it takes, any name where None.
    `command`: the field takes one command string in place of its nested fields."""

    def __init__(
        self,
        name: str,
        help: str,
        need: str = REQUIRED,
        fields: tuple[Field, ...] = (),
        names: tuple[str, ...] | None = None,
        command: bool = False,
    ) -> None:
        self.name = name
        self.help = help
        self.need = need
        self.fields = fields
        self.names = names
        self.command = command


# The model sizes from the fastest, lowest-cost model to the most capable.
SIZES = ("sm", "md", "lg", "xl")
# Each harness's built-in model table,
# size -> model; a size left out runs the harness's default model.
BUILT_IN_MODELS = {
    "claude": {"sm": "haiku", "md": "sonnet", "lg": "opus", "xl": "fable"},
    "codex": {},
}

# The shell commands, run from the checkout root.
CHECK = Field(
    "check",
    "a command, read as check.feature, or the keys below",
    OPTIONAL,
    (
        Field("commit", "run on every commit", OPTIONAL),
        Field("feature", "run before a task's work or a base's merge joins a feature", OPTIONAL),
        Field("pr", "run before a PR is ready; default: feature", OPTIONAL),
    ),
    command=True,
)
CHECKOUT = Field(
    "checkout",
    "commands run from a checkout's root",
    OPTIONAL,
    (
        Field("setup", "after its creation", OPTIONAL),
        Field("teardown", "before its removal", OPTIONAL),
        Field("prune", "sweep leftovers of removed checkouts", OPTIONAL),
    ),
)
COMMAND_FIELDS = (CHECK, CHECKOUT)
# The commit hook reads a checkout's `epicycle.json` alone, so a workspace entry's `check` takes
# no `commit`.
ENTRY_CHECK = Field(
    CHECK.name,
    "as a checkout's, for an unmanaged repo or a branch without `epicycle.json`",
    OPTIONAL,
    tuple(field for field in CHECK.fields if field.name != "commit"),
    command=True,
)

# A checkout's `epicycle.json`.
VERSION = Field("version", "the pinned release; install writes it", PINNED)
COMMIT = Field("commit", "the pinned release's commit; install writes it", PINNED)
CHECKOUT_FIELDS = (VERSION, COMMIT, *COMMAND_FIELDS)

REMOTES = Field(
    "remotes",
    "remote name -> URL",
    fields=(
        Field("origin", "the repo's URL"),
        Field(
            UPSTREAM,
            "the repo that origin forks; sync syncs origin's default branch with it",
            OPTIONAL,
        ),
        Field("<remote>", "another remote's URL", OPTIONAL),
    ),
)
MANAGED = Field(
    layout.MANAGED,
    "true once the user accepts the repo's `epicycle.json`, hooks, skills and `AGENTS.md`, "
    "false once they leave the repo alone; `epc repo manage` and `epc repo unmanage` set it",
    OPTIONAL,
)
REPO_FIELDS = (
    REMOTES,
    ENTRY_CHECK,
    Field(
        CHECKOUT.name,
        "as a checkout's, for an unmanaged repo or a branch without `epicycle.json`",
        OPTIONAL,
        CHECKOUT.fields,
    ),
    MANAGED,
)
APP = Field("app", "the app ID, a positive integer")
KEY = Field("key", "the path to the app's key")
AGENT_FIELDS = (APP, KEY)
MODELS = Field(
    "models",
    "harness -> size -> model name or alias at launch; overrides the kit's tables",
    OPTIONAL,
    (
        Field(
            "<harness>",
            "the harness's model sizes",
            OPTIONAL,
            (Field("<size>", "the model name or alias at launch", OPTIONAL, names=SIZES),),
            names=tuple(BUILT_IN_MODELS),
        ),
    ),
)

AGENT = Field(
    "agent", "the agents' app, over $XDG_CONFIG_HOME/epicycle/agent.json", OPTIONAL, AGENT_FIELDS
)
ACCOUNTS = Field("accounts", "the GitHub logins of the machine accounts agents use", OPTIONAL)
REPOS = Field(
    "repos",
    "the workspace's repos",
    fields=(Field("<repo>", "the repo's entry", fields=REPO_FIELDS),),
)

# The commands that set MANAGED to true and to false.
MANAGE = "epc repo manage {repo}"
UNMANAGE = "epc repo unmanage {repo}"

# A workspace's `epicycle.json`.
WORKSPACE_FIELDS = (
    REPOS,
    Field(
        "version",
        "the workspace's pin; version main runs the kit's primary checkout in place",
        OPTIONAL,
    ),
    Field("commit", "the pinned version's commit", OPTIONAL),
    AGENT,
    ACCOUNTS,
    MODELS,
)

PIN = tuple(field.name for field in CHECKOUT_FIELDS if field.need == PINNED)
GROUPS = tuple(field.name for field in COMMAND_FIELDS)


def field_names(fields: tuple[Field, ...]) -> list[str]:
    return [field.name for field in fields]


def holding(fields: tuple[Field, ...]) -> str:
    """The fields as a sentence's list: optional ones in brackets."""
    named = [field.name if field.need == REQUIRED else f"[{field.name}]" for field in fields]
    return named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]


def field_problems(label: str, value: object, required: bool) -> list[str]:
    if value is None:
        return [f"{label} is required"] if required else []
    return [] if non_empty(value) else [f"{label} must be a non-empty string"]


def group_problems(
    data: dict[str, Any], prefix: str = "", groups: tuple[Field, ...] = COMMAND_FIELDS
) -> list[str]:
    out = []
    for group in groups:
        value = data.get(group.name)
        if value is None or isinstance(value, dict) or (group.command and non_empty(value)):
            continue
        command = "a command or " if group.command else ""
        out.append(
            f"{prefix}{group.name} must be {command}an object holding {holding(group.fields)}"
        )
    for group in groups:
        value = data.get(group.name)
        if not isinstance(value, dict):
            continue
        known = field_names(group.fields)
        if group.name == CHECK.name and all(held is None for held in value.values()):
            named = " or ".join(known)
            out.append(f"{prefix}{group.name} holds no command; name {named}, or remove it")
        holder = f"a workspace entry's {group.name}" if group is ENTRY_CHECK else group.name
        out += [
            f"unknown field '{prefix}{group.name}.{k}'; {holder} holds {', '.join(known)}"
            for k in value
            if k not in known
        ]
        for key in group.fields:
            out += field_problems(
                f"{prefix}{group.name}.{key.name}", value.get(key.name), key.need == REQUIRED
            )
    return out


def problems(data: dict[str, Any]) -> list[str]:
    known = field_names(CHECKOUT_FIELDS)
    out = [
        f"unknown field {key!r}; {CONFIG} holds {', '.join(known)}"
        for key in data
        if key not in known
    ]
    return out + group_problems(data)


ACCOUNTS_SHAPE = '["octo-agent"]'
LOGIN = re.compile(r"[A-Za-z0-9_-]+")


def accounts(data: dict[str, Any]) -> list[str] | None:
    """The accounts of a workspace's config, each once ignoring case;
    None for a value that is no list of logins."""
    value = data.get(ACCOUNTS.name, [])
    if not isinstance(value, list) or not all(
        isinstance(name, str) and LOGIN.fullmatch(name) for name in value
    ):
        return None
    return list({name.lower(): name for name in value}.values())


def missing_config(root: str | Path, managed: bool) -> str | None:
    """Why the checkout at root, of a managed repo, holds no epicycle.json,
    and what brings it one; None where it holds one or the repo is unmanaged."""
    if not managed or (Path(root) / CONFIG).is_file():
        return None
    place = layout.locate(Path(root).resolve())
    if place is not None and place.kind in ("feature", "task") and default_holds_config(place):
        assert place.folder is not None
        return (
            f"the checkout's branch holds no {CONFIG} yet; "
            f"run `epc worktree merge {shlex.quote(place.folder)}`"
        )
    return f"its default branch holds no {CONFIG}; its check applies once a branch adding it merges"


def default_holds_config(place: layout.Place) -> bool:
    """Whether the default branch of the repo of place holds an epicycle.json:
    read at origin/HEAD, else in the primary checkout."""
    from . import git

    assert place.root is not None and place.repo is not None
    head = "refs/remotes/origin/HEAD"
    if git.has_ref(place.root, head):
        return git.read_git("cat-file", "-e", f"{head}:{CONFIG}", cwd=place.root) is not None
    return (layout.path(place.workspace, place.repo) / CONFIG).is_file()


def no_check(repo: str, root: str | Path, managed: bool) -> str:
    """The warning for the checkout of repo at root, which holds no check."""
    missing = missing_config(root, managed)
    if missing:
        return f"{repo}: {missing}"
    home = f"its {CONFIG}" if managed else f"the workspace's entry for {repo}"
    return f"{repo} holds no check; declare check.feature in {home}"


def lacks_check(repo: str, kind: str) -> str:
    """The line for repo's checkout holding a check, and no check.<kind>."""
    return f"{repo} names no check.{kind}"


# Branch config key of a feature: the branch it was cut from and merges into.
BASE_KEY = "epicycleBase"

# Set to 1 for the epc and git commands epc setup runs; mutes the no-check warning.
IN_SETUP = environment.SETUP.name


def warn_no_check(prefix: str, repo: str, root: str | Path, managed: bool) -> None:
    if environment.SETUP.read() != "1":
        print(f"{prefix}: warning: {no_check(repo, root, managed)}", file=sys.stderr)


class Config:
    """The commands for a checkout, from a managed repo's epicycle.json
    or the workspace's entry for the repo.
    A check not named there is None, but check_pr falls back to check_feature."""

    def __init__(self, data: dict[str, Any]) -> None:
        found = problems(data)
        if found:
            raise ConfigError(f"{CONFIG}: " + "; ".join(found))
        check = data.get("check") or {}
        check = {"feature": check} if isinstance(check, str) else check
        self.check_commit = check.get("commit")
        self.check_feature = check.get("feature")
        self.check_pr = check.get("pr") or self.check_feature
        self.checkout = dict(data.get("checkout") or {})

    @property
    def holds_check(self) -> bool:
        return any((self.check_commit, self.check_feature, self.check_pr))


class Pairs(dict[str, object]):
    """A parsed JSON object, keeping each key its text repeats."""

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        super().__init__(pairs)
        keys = [key for key, _ in pairs]
        self.repeated = sorted({key for key in keys if keys.count(key) > 1})


def read(root: str | Path) -> tuple[str, Any]:
    path = Path(root) / CONFIG
    if not path.is_file():
        raise ConfigError(f"{CONFIG} is missing at {root}")
    try:
        text = path.read_text(encoding="utf-8")
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")
    return text, parse(text)


def parse(text: str) -> object:
    try:
        return json.loads(text, object_pairs_hook=Pairs)
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")


def as_object(data: object) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG} must be a JSON object")
    return data


def read_object(root: str | Path) -> dict[str, Any]:
    return as_object(read(root)[1])


def load(root: str | Path) -> Config:
    return Config(read_object(root))


AGENT_SHAPE = '{"app": <ID>, "key": <path>}'


def agent_problems(entry: object, prefix: str = "agent.") -> list[str]:
    if not isinstance(entry, dict):
        label = prefix.rstrip(".") or "the agents' app"
        return [f"{label} must be an object: {AGENT_SHAPE}"]
    known = field_names(AGENT_FIELDS)
    out = [
        f"unknown field '{prefix}{key}'; {AGENT_SHAPE} holds {' and '.join(known)}"
        for key in entry
        if key not in known
    ]
    for field in AGENT_FIELDS:
        value = entry.get(field.name)
        if value is None:
            out.append(f"{prefix}{field.name} is required: {AGENT_SHAPE}")
        elif field is APP:
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                out.append(f"{prefix}app must be the app's ID, a positive integer")
        else:
            out += field_problems(f"{prefix}{field.name}", value, False)
    return out


REPOS_SHAPE = "repos must be an object, repo name to its entry"
REPO_NAME = re.compile(layout.REPO_PATTERN)
REPO_NAME_RULE = "letters, digits, ., _ and -, opening with neither . nor -"


def names_repo_folder(name: str) -> bool:
    return bool(REPO_NAME.fullmatch(name))


def origin(entry: dict[str, Any]) -> str:
    return entry["remotes"]["origin"]


def entry_origin(entry: object) -> str | None:
    """The origin's URL of an entry whose schema is unchecked; None without one."""
    remotes = entry.get("remotes") if isinstance(entry, dict) else None
    url = remotes.get("origin") if isinstance(remotes, dict) else None
    return url if isinstance(url, str) and non_empty(url) else None


def upstream(entry: dict[str, Any]) -> str | None:
    """The URL of the repo origin forks; None for an entry that lists no upstream."""
    return entry["remotes"].get(UPSTREAM)


def holds_user(url: object) -> bool:
    return isinstance(url, str) and layout.bare_url(url) != url


def repo_problems(name: str, entry: object) -> list[str]:
    if not names_repo_folder(name):
        return [f"repos holds {name!r}, which names no repo folder: {REPO_NAME_RULE}"]
    if not isinstance(entry, dict):
        return [f"repos.{name} must be an object holding {holding(REPO_FIELDS)}"]
    known = field_names(REPO_FIELDS)
    out = [
        f"unknown field 'repos.{name}.{key}'; a repos entry holds {', '.join(known)}"
        for key in entry
        if key not in known
    ]
    remotes = entry.get(REMOTES.name)
    required = [field.name for field in REMOTES.fields if field.need == REQUIRED]
    if not isinstance(remotes, dict):
        out += [
            f"repos.{name}.{REMOTES.name}.{key} is required: {REMOTES.name} maps each remote's name to its URL"
            for key in required
        ]
    else:
        for remote in [*required, *(remote for remote in remotes if remote not in required)]:
            out += field_problems(
                f"repos.{name}.{REMOTES.name}.{remote}", remotes.get(remote), True
            )
        out += [
            f"repos.{name}.{REMOTES.name}.{remote} holds credentials; remove them from the URL"
            for remote, url in remotes.items()
            if holds_user(url)
        ]
    if MANAGED.name in entry and not isinstance(entry[MANAGED.name], bool):
        out.append(f"repos.{name}.{MANAGED.name} must be true or false")
    return out + group_problems(entry, f"repos.{name}.", (ENTRY_CHECK, CHECKOUT))


def shared_problems(repos: dict[str, Any]) -> list[str]:
    out, names, origins = [], {}, {}
    for name, entry in repos.items():
        twin = names.setdefault(name.lower(), name)
        if twin != name:
            out.append(f"repos holds {twin} and {name}, one name ignoring case")
        url = entry_origin(entry)
        if url and not holds_user(url):
            held = origins.setdefault(url, name)
            if held != name:
                out.append(f"repos {held} and {name} share the origin {url}")
    return out


MODELS_SHAPE = '{"claude": {"lg": "<model>"}}'


def models_problems(entry: object, prefix: str = "models") -> list[str]:
    if not isinstance(entry, dict):
        return [f"{prefix} must be an object of harness to size to model: {MODELS_SHAPE}"]
    (harness_level,) = MODELS.fields
    (size_level,) = harness_level.fields
    assert harness_level.names is not None and size_level.names is not None
    out = []
    for harness, sizes in entry.items():
        if harness not in harness_level.names:
            out.append(
                f"unknown field '{prefix}.{harness}'; {prefix} holds {', '.join(harness_level.names)}"
            )
        elif not isinstance(sizes, dict):
            out.append(f"{prefix}.{harness} must be an object of size to model: {MODELS_SHAPE}")
        else:
            for size, model in sizes.items():
                label = f"{prefix}.{harness}.{size}"
                if size not in size_level.names:
                    out.append(
                        f"unknown field '{label}'; {prefix}.{harness} holds {', '.join(size_level.names)}"
                    )
                elif not isinstance(model, str) or not model or re.search(r"\s", model):
                    out.append(
                        f"{label} must be a model name, a non-empty string with no whitespace"
                    )
    return out


def resolved_models(harness: str | None, data: dict[str, Any]) -> dict[str, str]:
    found = {**BUILT_IN_MODELS.get(harness, {}), **((data.get("models") or {}).get(harness) or {})}
    return {size: found[size] for size in SIZES if size in found}


def workspace_problems(data: dict[str, Any]) -> list[str]:
    known = field_names(WORKSPACE_FIELDS)
    out = [
        f"unknown field {key!r}; the workspace's {CONFIG} holds {', '.join(known)}"
        for key in data
        if key not in known
    ]
    for field in WORKSPACE_FIELDS:
        if not field.fields and field is not ACCOUNTS:
            out += field_problems(field.name, data.get(field.name), field.need == REQUIRED)
    if data.get("commit") is not None:
        if data.get("version") is None:
            out.append("commit takes the version it belongs to")
        elif data.get("version") == layout.MAIN:
            out.append(f"version {layout.MAIN} runs the kit's primary checkout and takes no commit")
    if AGENT.name in data:
        out += agent_problems(data[AGENT.name])
    if ACCOUNTS.name in data and accounts(data) is None:
        out.append(f"{ACCOUNTS.name} must be a list of GitHub logins: {ACCOUNTS_SHAPE}")
    if MODELS.name in data:
        out += models_problems(data[MODELS.name])
    repos = data.get(REPOS.name)
    if not isinstance(repos, dict):
        return out + [REPOS_SHAPE]
    out += [f"repos holds {name} more than once" for name in getattr(repos, "repeated", ())]
    for name, entry in repos.items():
        out += repo_problems(name, entry)
    return out + shared_problems(repos)


def load_workspace(root: str | Path) -> layout.Workspace:
    data = read_object(root)
    found = workspace_problems(data)
    if found:
        raise ConfigError(f"{Path(root) / CONFIG}: " + "; ".join(found))
    return layout.Workspace(
        root,
        {name: dict(entry) for name, entry in data["repos"].items()},
        data.get("version"),
        data.get("commit"),
    )


def answered(workspace: layout.Workspace, repo: str) -> bool:
    """Whether the user accepted repo's own files or left the repo alone."""
    entry = workspace.repos.get(repo)
    return isinstance(entry, dict) and MANAGED.name in entry


def unread(workspace: layout.Workspace, repo: str, root: str | Path) -> str | None:
    """The line for repo's checkout at root, which holds an epicycle.json
    the user neither accepted nor left alone; None for any other checkout."""
    if answered(workspace, repo) or not (Path(root) / CONFIG).is_file():
        return None
    return (
        f"{repo} is unmanaged and its {CONFIG} unread; the user runs "
        f"`{MANAGE.format(repo=repo)}`, or `{UNMANAGE.format(repo=repo)}` to leave it alone"
    )


def checkout_commands(workspace: layout.Workspace, repo: str, root: str | Path) -> Config:
    if managed(workspace, repo) and (Path(root) / CONFIG).is_file():
        return load(root)
    if repo not in workspace.repos:
        raise ConfigError(f"the workspace's {CONFIG} holds no repo {repo!r}")
    entry = workspace.repos[repo]
    return Config({group: entry[group] for group in GROUPS if group in entry})


def nesting(text: str, at: int) -> int:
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


def pinned_text(text: str, config: dict[str, Any], version: str, commit: str) -> str:
    """The config text with the pin set, keeping the project's layout where it can."""
    want = dict(config, version=version, commit=commit)
    edited, missing = text, []
    for key, value in (("version", version), ("commit", commit)):
        pattern = re.compile(rf'("{key}"\s*:\s*)"[^"\\]*"')
        top = next((m for m in pattern.finditer(edited) if nesting(edited, m.start()) == 1), None)
        if top:
            edited = edited[: top.start()] + top.group(1) + json.dumps(value) + edited[top.end() :]
        else:
            missing.append(f'"{key}": {json.dumps(value)},')
    # Missing keys open the object, each followed by the space before its first key.
    opening = re.match(r"\s*\{(\s*)", edited)
    if missing and opening:
        space = opening.group(1) or " "
        edited = (
            edited[: opening.end()]
            + "".join(pin + space for pin in missing)
            + edited[opening.end() :]
        )
    try:
        if json.loads(edited) == want:
            return edited
    except ValueError:
        pass
    ordered = {"version": version, "commit": commit, **want}
    return json.dumps(ordered, indent=2) + "\n"
