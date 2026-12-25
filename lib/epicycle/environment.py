"""The environment variables epc reads, one entry each, and the copy a child process takes."""

from __future__ import annotations

import os


class Variable:
    """One variable: its name, its help and its value's default.
    `listed` entries are the ones `epc -h` prints."""

    def __init__(self, name: str, help: str, default: str = "", listed: bool = True) -> None:
        self.name = name
        self.help = help
        self.default = default
        self.listed = listed

    def read(self, env: dict[str, str] | None = None) -> str:
        """The value in `env`, else in the process's environment now;
        the default where it is unset or empty."""
        source = os.environ if env is None else env
        return source.get(self.name) or self.default


REMOTE = Variable("EPICYCLE_REMOTE", "kit git URL", "https://github.com/astralarium/epicycle.git")
ARCHIVE = Variable(
    "EPICYCLE_ARCHIVE",
    "archive URL with {commit}",
    "https://github.com/astralarium/epicycle/archive/{commit}.tar.gz",
)
CACHE = Variable(
    "EPICYCLE_CACHE",
    "cache folder for kit releases, the check lock and the agents' tokens; "
    "default: ${XDG_CACHE_HOME:-~/.cache}/epicycle",
)
GITHUB_API = Variable("EPICYCLE_GITHUB_API", "API base URL", "https://api.github.com")
GITHUB_GIT = Variable("EPICYCLE_GITHUB_GIT", "push base URL", "https://github.com")
USER = Variable(
    "EPICYCLE_USER", "the user's login; default: the agents' app's owner, else the token's"
)
AGENT = Variable("EPICYCLE_AGENT", "set in an agent session by `epc agent env`")
APP = Variable(
    "EPICYCLE_APP",
    "the agents' app ID, with EPICYCLE_APP_KEY; default: the workspace's agent, "
    "else the user's agent.json",
)
APP_KEY = Variable("EPICYCLE_APP_KEY", "the agents' app key's text")
GH_TOKEN = Variable(
    "GH_TOKEN", "the user's token; default, and in an agent session: `gh auth token`"
)
GH_REPO = Variable("GH_REPO", "the repo a gh command acts on", listed=False)
XDG_CACHE_HOME = Variable("XDG_CACHE_HOME", "the cache base; default: ~/.cache")
XDG_CONFIG_HOME = Variable(
    "XDG_CONFIG_HOME", "the config base, with the user's agent.json; default: ~/.config"
)
TURN = Variable(
    "EPICYCLE_TURN",
    "set by epc in a check turn's command as `<pid>:<check>`; a command in a turn runs at once",
)
CHECK_KIND = Variable(
    "EPICYCLE_CHECK_KIND", "set by epc for each check it runs: commit, feature or pr"
)
CHECK_BASE = Variable(
    "EPICYCLE_CHECK_BASE",
    "set by epc for each check it runs: the commit to measure the change from, "
    "unset where git names none",
)
CHECK_INDEX = Variable(
    "EPICYCLE_CHECK_INDEX",
    "set by epc for a commit's check: the absolute path of the commit's index",
)
INSTALLER = Variable(
    "EPICYCLE_INSTALLER",
    "set by epc to 1 in the installer's children, which hand off to no other installer",
)
SETUP = Variable(
    "EPICYCLE_SETUP",
    "set by epc to 1 in the epc and git commands `epc setup` runs; mutes the no-check warning",
)
CLAUDECODE = Variable(
    "CLAUDECODE",
    "set by Claude Code in its session; read by setup's restart step and `epc agent env`",
)
CLAUDE_CODE_ENTRYPOINT = Variable(
    "CLAUDE_CODE_ENTRYPOINT", "set by Claude Code in its session; read by setup's restart step"
)
CODEX_SESSION_ID = Variable(
    "CODEX_SESSION_ID",
    "set by Codex in its session; read by setup's restart step and `epc agent env`",
)
CODEX_THREAD_ID = Variable(
    "CODEX_THREAD_ID",
    "set by Codex in its session; read by setup's restart step and `epc agent env`",
)
GIT_CEILING_DIRECTORIES = Variable(
    "GIT_CEILING_DIRECTORIES", "git's ceiling folders for the checkout search", listed=False
)
GIT_INDEX_FILE = Variable("GIT_INDEX_FILE", "the index git names to a hook", listed=False)
PATH = Variable("PATH", "the shell's command search path", listed=False)
NO_COLOR = Variable("NO_COLOR", "set, drops the color of a terminal's output", listed=False)
TERM = Variable("TERM", "the terminal's kind; dumb takes no color", listed=False)

VARIABLES = (
    REMOTE,
    ARCHIVE,
    CACHE,
    GITHUB_API,
    GITHUB_GIT,
    USER,
    AGENT,
    APP,
    APP_KEY,
    GH_TOKEN,
    GH_REPO,
    XDG_CACHE_HOME,
    XDG_CONFIG_HOME,
    TURN,
    CHECK_KIND,
    CHECK_BASE,
    CHECK_INDEX,
    INSTALLER,
    SETUP,
    CLAUDECODE,
    CLAUDE_CODE_ENTRYPOINT,
    CODEX_SESSION_ID,
    CODEX_THREAD_ID,
    GIT_CEILING_DIRECTORIES,
    GIT_INDEX_FILE,
    PATH,
    NO_COLOR,
    TERM,
)


def agent_session() -> bool:
    return bool(AGENT.read().strip())


def copy(without: tuple[str, ...] = ()) -> dict[str, str]:
    """The process's environment as a new dict, less the names given."""
    return {name: value for name, value in os.environ.items() if name not in without}
