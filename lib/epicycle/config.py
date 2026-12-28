"""A checkout's and a workspace's `epicycle.json`, and the commands each checkout runs."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

from . import environment
from . import launcher
from . import layout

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
GIT_FLOOR = (2, 54)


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
    return environment.copy(without=HOOK_GIT_VARIABLES)


def checkout_root(cwd: str | Path | None = None) -> Path:
    root = layout.checkout_root(Path(cwd or os.getcwd()))
    if root is None:
        raise ConfigError("not inside a git checkout")
    return root


def non_empty(value: object) -> bool:
    return isinstance(value, str) and value.strip() != ""


REQUIRED = "required"
OPTIONAL = "optional"
UPSTREAM = "upstream"


class Field:
    """One config field: its need (required or optional) and its nested fields.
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
        Field(
            "setup", "after its creation, and before `epc feature check` runs check.pr", OPTIONAL
        ),
        Field("teardown", "before its removal", OPTIONAL),
        Field("prune", "sweep leftovers of removed checkouts", OPTIONAL),
    ),
)
COMMAND_FIELDS = (CHECK, CHECKOUT)
# A workspace entry's `check` serves a checkout without `epicycle.json`, whose pre-commit hook
# runs no check: it takes no `commit`.
ENTRY_CHECK = Field(
    CHECK.name,
    "as a checkout's, for a checkout without `epicycle.json`",
    OPTIONAL,
    tuple(field for field in CHECK.fields if field.name != "commit"),
    command=True,
)

# A checkout's `epicycle.json`.
MINIMUM = Field(
    "minimum_version", "the oldest release that works in the repo; install writes it", OPTIONAL
)
CHECKOUT_FIELDS = (MINIMUM, *COMMAND_FIELDS)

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
REPO_FIELDS = (
    REMOTES,
    ENTRY_CHECK,
    Field(
        CHECKOUT.name,
        "as a checkout's, for a checkout without `epicycle.json`",
        OPTIONAL,
        CHECKOUT.fields,
    ),
)
APP = Field("app", "the app ID, a positive integer")
KEY = Field("key", "the path to the app's key")
APP_FIELDS = (APP, KEY)
ACCOUNT = Field("account", "the GitHub login of a machine account, in place of app and key")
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
    "agent",
    "app and key, or account; over $XDG_CONFIG_HOME/epicycle/agent.json",
    OPTIONAL,
    tuple(Field(field.name, field.help, OPTIONAL) for field in (*APP_FIELDS, ACCOUNT)),
)
USER = Field(
    "user",
    "the GitHub login of the person who works here: takes assignments and review requests",
    OPTIONAL,
)
REPOS = Field(
    "repos",
    "the workspace's repos",
    fields=(Field("<repo>", "the repo's entry", fields=REPO_FIELDS),),
)

VERSION = Field("version", "main: run the workspace's checkout of the kit", OPTIONAL)

# A workspace's `epicycle.json`.
WORKSPACE_FIELDS = (
    REPOS,
    VERSION,
    USER,
    AGENT,
    MODELS,
)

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


def unknown_field(field: str, holder: str, known: str) -> str:
    return (
        f"unknown field {field!r}; {holder} holds {known}: delete the field, "
        f"or {launcher.UPGRADE} where a newer epc knows it"
    )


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
            unknown_field(f"{prefix}{group.name}.{k}", holder, ", ".join(known))
            for k in value
            if k not in known
        ]
        for key in group.fields:
            out += field_problems(
                f"{prefix}{group.name}.{key.name}", value.get(key.name), key.need == REQUIRED
            )
    return out


def too_new(data: dict[str, Any]) -> str | None:
    """The refusal of a repo whose config, data, asks for a newer release than this kit; else None.
    A kit that is no release meets every minimum."""
    minimum, own = data.get(MINIMUM.name), launcher.own_release()
    asked, held = launcher.release_key(minimum), launcher.release_key(own)
    if asked and held and asked > held:
        return f"the repo needs epc {minimum} or later, and this epc is {own}; {launcher.UPGRADE}"
    return None


def problems(data: dict[str, Any]) -> list[str]:
    """The problems of a repo's config.
    too_new's stands alone: a newer release may know what this one would refuse."""
    refused = too_new(data)
    if refused:
        return [refused]
    known = field_names(CHECKOUT_FIELDS)
    out = [unknown_field(key, CONFIG, ", ".join(known)) for key in data if key not in known]
    minimum = data.get(MINIMUM.name)
    if minimum is not None and not launcher.release_key(minimum):
        out.append(f"{MINIMUM.name} {minimum!r} is not a release version (vMAJOR.MINOR.PATCH)")
    return out + group_problems(data)


def origin_holds_config(root: str | Path) -> bool | None:
    """Whether the commit at origin/HEAD of the checkout at root holds an epicycle.json;
    None without that ref."""
    from . import git

    head = "refs/remotes/origin/HEAD"
    if not git.has_ref(root, head):
        return None
    return git.read_git("cat-file", "-e", f"{head}:{CONFIG}", cwd=root) is not None


def default_holds_config(place: layout.Place) -> bool:
    """Whether the default branch of the repo of place holds an epicycle.json:
    read at origin/HEAD, else in the primary checkout."""
    assert place.root is not None and place.repo is not None
    held = origin_holds_config(place.root)
    if held is not None:
        return held
    return (layout.path(place.workspace, place.repo) / CONFIG).is_file()


def no_check(repo: str, root: str | Path) -> str:
    """The warning for the checkout of repo at root, which holds no check;
    it names what brings the checkout one."""
    lacks = (
        f"{repo} has no check; an agent proposes one with `epc issue needs <issue> --ask check <text>`; "
        "declare it as check.feature in"
    )
    if (Path(root) / CONFIG).is_file():
        return f"{lacks} its {CONFIG}"
    place = layout.locate(Path(root).resolve())
    if place is not None and place.kind in ("feature", "task") and default_holds_config(place):
        assert place.folder is not None
        return (
            f"{repo}: the checkout's branch holds no {CONFIG} yet; "
            f"run `epc feature merge {shlex.quote(place.folder)}`"
        )
    return f"{lacks} the workspace's entry for {repo}"


def lacks_check(repo: str, kind: str) -> str:
    """The line for repo's checkout holding a check, and no check.<kind>."""
    return f"{repo} names no check.{kind}"


# Branch config key of a feature: the branch it was cut from and merges into.
BASE_KEY = "epicycleBase"
# Branch config key of a feature: its start commit;
# epc feature start resumes a local branch that holds one.
START_KEY = "epicycleStart"


def warn_no_check(prefix: str, repo: str, root: str | Path) -> None:
    print(f"{prefix}: warning: {no_check(repo, root)}", file=sys.stderr)


class Config:
    """The commands for a checkout, from its epicycle.json or the workspace's entry for the repo.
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


def checkout_too_new(root: str | Path) -> str | None:
    """too_new of the checkout at root, opening with its file's path.
    A config that fails to read is left to load."""
    try:
        refused = too_new(read_object(root))
    except ConfigError:
        return None
    return f"{Path(root) / CONFIG}: {refused}" if refused else None


def load(root: str | Path) -> Config:
    return Config(read_object(root))


AGENT_SHAPE = '{"app": <ID>, "key": <path>}'
ACCOUNT_SHAPE = '{"account": "<login>"}'
LOGIN = re.compile(r"[A-Za-z0-9_-]+")


def agent_field_problems(value: object) -> list[str]:
    """The problems of a workspace's agent field."""
    if not isinstance(value, dict):
        return [f"agent must be an object: {AGENT_SHAPE} or {ACCOUNT_SHAPE}"]
    if ACCOUNT.name not in value:
        if any(field.name in value for field in APP_FIELDS):
            return agent_problems(value)
        forms = f"{AGENT_SHAPE} or {ACCOUNT_SHAPE}"
        unknown = [unknown_field(f"agent.{key}", "agent", forms) for key in value]
        return unknown or [f"agent is empty; it holds {forms}"]
    held = " and ".join(field.name for field in APP_FIELDS if field.name in value)
    if held:
        return [f"agent holds account beside {held}; remove account, or remove {held}"]
    out = [
        unknown_field(f"agent.{key}", ACCOUNT_SHAPE, "account")
        for key in value
        if key != ACCOUNT.name
    ]
    login = value[ACCOUNT.name]
    if not isinstance(login, str) or not LOGIN.fullmatch(login):
        out.append(f"agent.account must be a GitHub login: {ACCOUNT_SHAPE}")
    return out


def agent_account(data: dict[str, Any]) -> str | None:
    """The machine account a workspace's config names, its agent field checked."""
    return (data.get(AGENT.name) or {}).get(ACCOUNT.name)


def no_user(root: Path | None) -> str:
    """The message on a missing user field; root: the workspace, None outside one."""
    if root is None:
        return "no workspace here names its user; `epc setup` names the steps to a workspace"
    return f'{root / CONFIG} names no user; the user adds "user": "<their GitHub login>" there'


def user_problems(data: dict[str, Any]) -> list[str]:
    """The problems of a workspace's user field."""
    login, agent = data.get(USER.name), data.get(AGENT.name)
    if login is None:
        return []
    if not isinstance(login, str) or not LOGIN.fullmatch(login):
        return ['user must be a GitHub login: "user": "<login>"']
    account = agent.get(ACCOUNT.name) if isinstance(agent, dict) else None
    if isinstance(account, str) and account.lower() == login.lower():
        return [f"user and agent.account both name {login}; set user to your own GitHub login"]
    return []


def agent_problems(entry: object, prefix: str = "agent.") -> list[str]:
    """The problems of an app and its key: the agent field's, or with no prefix agent.json's."""
    if not isinstance(entry, dict):
        label = prefix.rstrip(".") or "the agents' app"
        return [f"{label} must be an object: {AGENT_SHAPE}"]
    known = field_names(APP_FIELDS)
    out = [
        unknown_field(f"{prefix}{key}", AGENT_SHAPE, " and ".join(known))
        for key in entry
        if key not in known
    ]
    for field in APP_FIELDS:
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
    return entry_url(entry, "origin")


def entry_url(entry: object, remote: str) -> str | None:
    """The URL of remote in an entry whose schema is unchecked; None without one."""
    remotes = entry.get("remotes") if isinstance(entry, dict) else None
    url = remotes.get(remote) if isinstance(remotes, dict) else None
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
        unknown_field(f"repos.{name}.{key}", "a repos entry", ", ".join(known))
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
            out.append(unknown_field(f"{prefix}.{harness}", prefix, ", ".join(harness_level.names)))
        elif not isinstance(sizes, dict):
            out.append(f"{prefix}.{harness} must be an object of size to model: {MODELS_SHAPE}")
        else:
            for size, model in sizes.items():
                label = f"{prefix}.{harness}.{size}"
                if size not in size_level.names:
                    out.append(
                        unknown_field(label, f"{prefix}.{harness}", ", ".join(size_level.names))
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
        unknown_field(key, f"the workspace's {CONFIG}", ", ".join(known))
        for key in data
        if key not in known
    ]
    if data.get(VERSION.name, layout.MAIN) != layout.MAIN:
        out.append("version takes no release; delete the field, then run `epc sync`")
    out += user_problems(data)
    if AGENT.name in data:
        out += agent_field_problems(data[AGENT.name])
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
    )


def checkout_commands(workspace: layout.Workspace, repo: str, root: str | Path) -> Config:
    if (Path(root) / CONFIG).is_file():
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


def minimum_text(text: str, config: dict[str, Any], version: str) -> str:
    """The config text with version as its minimum_version,
    keeping the project's layout where it can."""
    field = MINIMUM.name
    want = {**config, field: version}
    edited = text
    pattern = re.compile(rf'("{field}"\s*:\s*)"[^"\\]*"')
    top = next((m for m in pattern.finditer(text) if nesting(text, m.start()) == 1), None)
    opening = re.match(r"\s*\{(\s*)", text)
    if top:
        edited = text[: top.start()] + top.group(1) + json.dumps(version) + text[top.end() :]
    elif opening:
        # A missing key opens the object, followed by the space before its first key.
        space = opening.group(1) or " "
        added = f'"{field}": {json.dumps(version)},'
        edited = text[: opening.end()] + added + space + text[opening.end() :]
    try:
        if json.loads(edited) == want:
            return edited
    except ValueError:
        pass
    ordered = {field: version, **want}
    return json.dumps(ordered, indent=2) + "\n"
