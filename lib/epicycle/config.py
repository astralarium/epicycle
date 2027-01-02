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
# Each harness's built-in model table, size -> model, with every size.
BUILT_IN_MODELS = {
    "claude": {"sm": "haiku", "md": "sonnet", "lg": "opus", "xl": "fable"},
}
# The effort levels of an agent, from the lowest.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
KIT_AGENTS = tuple(sorted(path.stem for path in (launcher.KIT / "agents").glob("*.md")))

# The shell commands, run from the checkout root.
CHECK = Field(
    "check",
    "a command, read as check.task, or the keys below",
    OPTIONAL,
    (
        Field("commit", "run on every commit", OPTIONAL),
        Field(
            "task",
            "run before a task or a resolved merge of the base goes onto a feature",
            OPTIONAL,
        ),
        Field(
            "feature",
            "run on this machine before a feature is marked ready; "
            "default: GitHub's checks on the PR, which may end after that, "
            "or check.task in a repo that has no workflow file or has an upstream",
            OPTIONAL,
        ),
    ),
    command=True,
)
CHECKOUT = Field(
    "checkout",
    "commands run from a checkout's root",
    OPTIONAL,
    (
        Field(
            "setup",
            "run in each worktree that epc adds, and before `epc feature check` runs check.feature; "
            "a setup keeps each file that exists",
            OPTIONAL,
        ),
        Field("teardown", "run before a checkout is removed", OPTIONAL),
        Field("prune", "deletes what removed checkouts leave behind", OPTIONAL),
    ),
)
COMMAND_FIELDS = (CHECK, CHECKOUT)
# A workspace entry's `check` serves a checkout without `epicycle.json`, whose pre-commit hook
# runs no check: it takes no `commit`.
ENTRY_CHECK = Field(
    CHECK.name,
    "same as a checkout's, for a checkout without `epicycle.json`",
    OPTIONAL,
    tuple(field for field in CHECK.fields if field.name != "commit"),
    command=True,
)

# A checkout's `epicycle.json`.
MINIMUM = Field("minimum_version", "the oldest release of epc that works in the repo", OPTIONAL)
CHECKOUT_FIELDS = (MINIMUM, *COMMAND_FIELDS)

REMOTES = Field(
    "remotes",
    "remote name -> URL",
    fields=(
        Field("origin", "the repo's URL"),
        Field(
            UPSTREAM,
            "the repo that origin forks; `epc sync` syncs origin's default branch with it",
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
        "same as a checkout's, for a checkout without `epicycle.json`",
        OPTIONAL,
        CHECKOUT.fields,
    ),
)
APP = Field("app", "the app ID, a positive integer")
KEY = Field("key", "the path to the app's key")
APP_FIELDS = (APP, KEY)
ACCOUNT = Field(
    "account",
    "the GitHub login of a machine account, spelled as on GitHub, in place of app and key",
)
MODELS = Field(
    "models",
    "size -> model; overrides the kit's table",
    OPTIONAL,
    (Field("<size>", "the model name or alias at launch", OPTIONAL, names=SIZES),),
)
EFFORT = Field(
    "effort",
    f"{', '.join(EFFORTS[:-1])} or {EFFORTS[-1]}; `epc sync` writes it into the agent's file",
    OPTIONAL,
)
AGENTS = Field(
    "agents",
    "agent -> its settings",
    OPTIONAL,
    (Field("<agent>", "an agent of the kit", OPTIONAL, (EFFORT,), names=KIT_AGENTS),),
)
HARNESS = Field(
    "harness",
    "harness -> its settings",
    OPTIONAL,
    (
        Field(
            "<harness>",
            "the harness's models and agents",
            OPTIONAL,
            (MODELS, AGENTS),
            names=tuple(BUILT_IN_MODELS),
        ),
    ),
)

AGENT = Field(
    "agent",
    "app and key, or account; overrides $XDG_CONFIG_HOME/epicycle/agent.json",
    OPTIONAL,
    tuple(Field(field.name, field.help, OPTIONAL) for field in (*APP_FIELDS, ACCOUNT)),
)
USER = Field(
    "user",
    "the user's GitHub login, for assignments and review requests",
    OPTIONAL,
)
REPOS = Field(
    "repos",
    "the workspace's repos",
    fields=(Field("<repo>", "the repo's entry", fields=REPO_FIELDS),),
)

# A workspace's `epicycle.json`.
WORKSPACE_FIELDS = (
    REPOS,
    USER,
    AGENT,
    HARNESS,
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
        f"unknown field {field!r}; {holder} has {known}: delete the field, "
        f"or, if a newer epc has it, {launcher.UPGRADE}"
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
        out.append(f"{prefix}{group.name} must be {command}an object with {holding(group.fields)}")
    for group in groups:
        value = data.get(group.name)
        if not isinstance(value, dict):
            continue
        known = field_names(group.fields)
        if group.name == CHECK.name and all(held is None for held in value.values()):
            named = ", ".join(known[:-1]) + " or " + known[-1]
            out.append(f"{prefix}{group.name} has no command; add {named}, or remove it")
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
    if (Path(root) / CONFIG).is_file():
        return f"{repo} has no check; add check.task to its {CONFIG}"
    place = layout.locate(Path(root).resolve())
    if place is not None and place.kind in ("feature", "task") and default_holds_config(place):
        assert place.folder is not None
        return (
            f"{repo}: no {CONFIG} in the branch; "
            f"run `epc feature merge {shlex.quote(place.folder)}`"
        )
    return (
        f"{repo} has no check; ask the user for one to add as check.task to the workspace's "
        f"entry for {repo}; a PR that adopts the kit brings its own"
    )


def lacks_check(repo: str, kind: str) -> str:
    """The line for repo's checkout holding a check, and no check.<kind>."""
    return f"{repo} has no check.{kind}"


# The keys epc writes in a branch's config, as branch.<branch>.<key>.
# Of a feature: the branch it was cut from and merges into.
BASE_KEY = "epicycleBase"
# Of a feature: its start commit; epc feature start resumes a local branch that holds one.
START_KEY = "epicycleStart"
# Of a feature: the --peers choice its folder was made with; unset for every repo.
PEERS_KEY = "epicyclePeers"
# Of a feature: the head `epc feature check` passed on, which epc pr ready reads.
CHECKED_KEY = "epicycleChecked"
# Of the branch of a merge's task folder: the commit of the base it merges.
BASE_COMMIT_KEY = "epicycleBaseCommit"
# Of a task: `<commit> <tip>`, the last task commit made
# and the commit of the task's branch that it was built from.
BUILT_KEY = "epicycleBuilt"
# Of a task: the commit a finish builds ahead of git commit, kept until the worktree is back.
MERGE_KEY = "epicycleMerge"


def warn_no_check(prefix: str, repo: str, root: str | Path) -> None:
    print(f"{prefix}: warning: {no_check(repo, root)}", file=sys.stderr)


class Config:
    """The commands for a checkout, from its epicycle.json or the workspace's entry for the repo.
    A check not named there is None, but check_feature falls back to check_task."""

    def __init__(self, data: dict[str, Any]) -> None:
        found = problems(data)
        if found:
            raise ConfigError(f"{CONFIG}: " + "; ".join(found))
        check = data.get("check") or {}
        check = {"task": check} if isinstance(check, str) else check
        self.check_commit = check.get("commit")
        self.check_task = check.get("task")
        self.names_feature_check = bool(check.get("feature"))
        self.check_feature = check.get("feature") or self.check_task
        self.checkout = dict(data.get("checkout") or {})

    @property
    def holds_check(self) -> bool:
        return any((self.check_commit, self.check_task, self.check_feature))


def read(root: str | Path) -> tuple[str, Any]:
    path = Path(root) / CONFIG
    if not path.is_file():
        raise ConfigError(f"{CONFIG} is missing at {root}")
    try:
        text = path.read_text(encoding="utf-8")
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")
    return text, parse(text)


def parse(text: str | bytes) -> object:
    try:
        return json.loads(text, object_pairs_hook=layout.unique_keys)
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


def agent_problems(value: object, prefix: str = "agent.") -> list[str]:
    """The problems of the agents' identity: the agent field's, or with no prefix agent.json's."""
    label, forms = prefix.rstrip(".") or "the file", f"{AGENT_SHAPE} or {ACCOUNT_SHAPE}"
    if not isinstance(value, dict):
        return [f"{label} must be an object: {forms}"]
    if ACCOUNT.name not in value:
        if any(field.name in value for field in APP_FIELDS):
            return app_problems(value, prefix)
        unknown = [unknown_field(f"{prefix}{key}", label, forms) for key in value]
        return unknown or [f"{label} is empty; give {forms}"]
    held = " and ".join(field.name for field in APP_FIELDS if field.name in value)
    if held:
        return [f"{label} has account as well as {held}; remove account, or remove {held}"]
    out = [
        unknown_field(f"{prefix}{key}", ACCOUNT_SHAPE, "account")
        for key in value
        if key != ACCOUNT.name
    ]
    login = value[ACCOUNT.name]
    if not isinstance(login, str) or not LOGIN.fullmatch(login):
        out.append(f"{prefix}account must be a GitHub login: {ACCOUNT_SHAPE}")
    return out


def no_user(root: Path | None) -> str:
    """The message on a missing user field; root: the workspace, None outside one."""
    if root is None:
        return "not in a workspace; run `epc setup`"
    return (
        f"{root / CONFIG} does not name a user; ask the user for their GitHub login, "
        'then add "user": "<login>" to it'
    )


def user_problems(data: dict[str, Any]) -> list[str]:
    """The problems of a workspace's user field."""
    login, agent = data.get(USER.name), data.get(AGENT.name)
    if login is None:
        return []
    if not isinstance(login, str) or not LOGIN.fullmatch(login):
        return ['user must be a GitHub login: "user": "<login>"']
    account = agent.get(ACCOUNT.name) if isinstance(agent, dict) else None
    return same_login(login, account, "agent.account")


def same_login(user: object, account: object, named: str) -> list[str]:
    """The problem of a user who is the agents' account, which the field named holds."""
    if isinstance(user, str) and isinstance(account, str) and user.lower() == account.lower():
        return [f"user and {named} both name {user}; set user to your own GitHub login"]
    return []


def app_problems(entry: dict[str, Any], prefix: str) -> list[str]:
    """The problems of an app and its key, the fields of entry, each named after prefix."""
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
REPO_NAME_RULE = "letters, digits, ., _ and -, not starting with . or -"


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
        return [f"repos has {name!r}, which is not a repo name; use {REPO_NAME_RULE}"]
    if not isinstance(entry, dict):
        return [f"repos.{name} must be an object with {holding(REPO_FIELDS)}"]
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
            f"repos.{name}.{REMOTES.name}.{remote} has credentials; remove them from the URL"
            for remote, url in remotes.items()
            if holds_user(url)
        ]
    return out + group_problems(entry, f"repos.{name}.", (ENTRY_CHECK, CHECKOUT))


def shared_problems(repos: dict[str, Any]) -> list[str]:
    out, names, origins = [], {}, {}
    for name, entry in repos.items():
        twin = names.setdefault(name.lower(), name)
        if twin != name:
            out.append(f"repos has {twin} and {name}, which differ only in case")
        url = entry_origin(entry)
        if url and not holds_user(url):
            held = origins.setdefault(url, name)
            if held != name:
                out.append(f"repos {held} and {name} share the origin {url}")
    return out


def harness_problems(entry: object, agents: bool = True) -> list[str]:
    """The problems of a workspace's harness field; without agents, none of those under agents."""
    out = []

    def level(label: str, value: object, known: tuple[str, ...]) -> list[tuple[str, object]]:
        """(label, value) of each entry of value that known names; the rest are problems."""
        if not isinstance(value, dict):
            out.append(f"{label} must be an object with any of {', '.join(known)}")
            return []
        out.extend(
            unknown_field(f"{label}.{key}", label, ", ".join(known))
            for key in value
            if key not in known
        )
        return [(f"{label}.{key}", held) for key, held in value.items() if key in known]

    for harness, settings in level(HARNESS.name, entry, tuple(BUILT_IN_MODELS)):
        for setting, held in level(harness, settings, (MODELS.name, AGENTS.name)):
            if setting == f"{harness}.{MODELS.name}":
                out += [
                    f"{label} must be a model name, a non-empty string with no whitespace"
                    for label, model in level(setting, held, SIZES)
                    if not isinstance(model, str) or not model or re.search(r"\s", model)
                ]
                continue
            for agent, fields in level(setting, held, KIT_AGENTS) if agents else ():
                out += [
                    f"{label} must be one of {', '.join(EFFORTS)}"
                    for label, effort in level(agent, fields, (EFFORT.name,))
                    if effort not in EFFORTS
                ]
    return out


def harness_settings(harness: str | None, data: dict[str, Any], setting: Field) -> dict[str, Any]:
    return data.get(HARNESS.name, {}).get(harness, {}).get(setting.name, {})


def resolved_models(harness: str | None, data: dict[str, Any]) -> dict[str, str]:
    found = {**BUILT_IN_MODELS.get(harness, {}), **harness_settings(harness, data, MODELS)}
    return {size: found[size] for size in SIZES if size in found}


def agent_efforts(harness: str, root: str | Path) -> dict[str, str] | None:
    """<agent>.md -> effort, as the workspace at root sets it; None where its field has problems."""
    data = read_object(root)
    if HARNESS.name in data and harness_problems(data[HARNESS.name]):
        return None
    agents = harness_settings(harness, data, AGENTS)
    return {f"{name}.md": held[EFFORT.name] for name, held in agents.items() if EFFORT.name in held}


def workspace_problems(data: dict[str, Any]) -> list[str]:
    known = field_names(WORKSPACE_FIELDS)
    out = [
        unknown_field(key, f"the workspace's {CONFIG}", ", ".join(known))
        for key in data
        if key not in known
    ]
    out += user_problems(data)
    if AGENT.name in data:
        out += agent_problems(data[AGENT.name])
    if HARNESS.name in data:
        out += harness_problems(data[HARNESS.name])
    repos = data.get(REPOS.name)
    if not isinstance(repos, dict):
        return out + [REPOS_SHAPE]
    for name, entry in repos.items():
        out += repo_problems(name, entry)
    return out + shared_problems(repos)


def load_workspace(root: str | Path) -> layout.Workspace:
    data = read_object(root)
    found = workspace_problems(data)
    if found:
        raise ConfigError(f"{Path(root) / CONFIG}: " + "; ".join(found))
    repos = {name: dict(entry) for name, entry in data["repos"].items()}
    for entry in repos.values():
        entry["remotes"] = {
            remote: from_root(root, url) for remote, url in entry["remotes"].items()
        }
    return layout.Workspace(root, repos)


def from_root(root: str | Path, url: str) -> str:
    """url, a remote URL of the workspace's config at root, which reads a path from there.
    Text that is no path on disk may be for git's insteadOf, and stays."""
    there = (Path(root) / os.path.expanduser(url)).exists()
    return layout.listed_url(root, url) if there else url


def checkout_commands(workspace: layout.Workspace, repo: str, root: str | Path) -> Config:
    if (Path(root) / CONFIG).is_file():
        return load(root)
    return entry_commands(workspace, repo)


def entry_commands(workspace: layout.Workspace, repo: str) -> Config:
    if repo not in workspace.repos:
        raise ConfigError(f"the workspace's {CONFIG} has no repo {repo!r}")
    entry = workspace.repos[repo]
    return Config({group: entry[group] for group in GROUPS if group in entry})
