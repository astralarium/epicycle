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

    def read(self) -> str:
        """The value in the process's environment now; the default where it is unset or empty."""
        return os.environ.get(self.name) or self.default

    def give(self, value: str) -> None:
        """Sets the variable for the commands that this process starts from here on."""
        os.environ[self.name] = value


class Secret:
    """A token whose text only reveal() gives; elsewhere it shows as its source.
    source: where the token comes from, such as a variable's name.
    fix: what the refusal of a malformed text tells its reader to do."""

    __slots__ = ("_text", "source")

    def __init__(
        self, text: str, source: str, fix: str = "set the token again, exactly as it was issued"
    ) -> None:
        self._text, self.source = text.strip(), source
        if not (self._text.isascii() and self._text.isprintable()) or " " in self._text:
            problem = "has a space, a control character or a non-ASCII character"
        elif not self._text:
            problem = "is empty"
        else:
            return
        raise ValueError(f"the token of {source} {problem}; {fix}")

    def reveal(self) -> str:
        return self._text

    def __repr__(self) -> str:
        return f"<token of {self.source}>"

    def __eq__(self, other: object) -> bool:
        return self._text == other._text if isinstance(other, Secret) else NotImplemented

    def __hash__(self) -> int:
        return hash(self._text)


class TokenVariable:
    """A variable that holds a token, which only token() reads."""

    default = ""

    def __init__(self, name: str, help: str, listed: bool = True) -> None:
        self.name, self.help, self.listed = name, help, listed

    def token(self) -> Secret | None:
        """None where the variable is unset or blank; raises Secret's ValueError."""
        text = os.environ.get(self.name, "")
        return Secret(text, self.name) if text.strip() else None


CACHE = Variable(
    "EPICYCLE_CACHE",
    "cache folder for the check lock and the agents' tokens; "
    "default: ${XDG_CACHE_HOME:-~/.cache}/epicycle",
)
GITHUB_API = Variable("EPICYCLE_GITHUB_API", "API base URL", "https://api.github.com", listed=False)
GITHUB_GIT = Variable("EPICYCLE_GITHUB_GIT", "push base URL", "https://github.com", listed=False)
AGENT = Variable("EPICYCLE_AGENT", "makes a session an agent's; `epc agent env` sets it")
MODELS = Variable(
    "EPICYCLE_MODELS",
    "set in an agent session by `epc agent env`: the model of each agent size, `<size>=<model> …`",
)
GH_TOKEN = TokenVariable(
    "GH_TOKEN",
    "the user's token, in place of `gh auth token`, which an agent's session always uses; "
    "also the agents' account's token, where gh has no login for that account or fails",
)
GH_REPO = Variable("GH_REPO", "the repo a gh command acts on", listed=False)
XDG_CACHE_HOME = Variable("XDG_CACHE_HOME", "the cache base; default: ~/.cache")
XDG_CONFIG_HOME = Variable(
    "XDG_CONFIG_HOME", "the config base, with the user's agent.json; default: ~/.config"
)
CLAUDE_CONFIG_DIR = Variable(
    "CLAUDE_CONFIG_DIR",
    "Claude Code's folder of the user's settings; default: ~/.claude",
    listed=False,
)
TURN = Variable(
    "EPICYCLE_TURN",
    "set by epc in a check turn's command as `<pid>:<check>`; a command in a turn runs at once",
)
SYNC = Variable(
    "EPICYCLE_SYNC", "set by epc in the commands of an `epc sync`: its process number", listed=False
)
CHECK_KIND = Variable(
    "EPICYCLE_CHECK_KIND", "set by epc for each check it runs: commit, task or feature"
)
CHECK_BASE = Variable(
    "EPICYCLE_CHECK_BASE",
    "set by epc for each check it runs: the commit to measure the change from, "
    "unset where git finds none",
)
CHECK_INDEX = Variable(
    "EPICYCLE_CHECK_INDEX",
    "set by epc for a commit's check: the absolute path of the commit's index",
)
CHILD_SESSION = Variable(
    "CLAUDE_CODE_CHILD_SESSION",
    "set by Claude Code in an agent's shell, monitor and hooks; marks the session as an agent's",
)
REMOTE_SESSION = Variable(
    "CLAUDE_CODE_REMOTE_SESSION_ID",
    "set by Claude Code in a cloud session: the session's ID, whose hash names the orchestrator",
)
GIT_CEILING_DIRECTORIES = Variable(
    "GIT_CEILING_DIRECTORIES", "git's ceiling folders for the checkout search", listed=False
)
GIT_INDEX_FILE = Variable("GIT_INDEX_FILE", "the index git names to a hook", listed=False)
PATH = Variable("PATH", "the shell's command search path", listed=False)
NO_COLOR = Variable("NO_COLOR", "set, drops the color of a terminal's output", listed=False)
TERM = Variable("TERM", "the terminal's kind; dumb takes no color", listed=False)

VARIABLES = (
    CACHE,
    GITHUB_API,
    GITHUB_GIT,
    AGENT,
    MODELS,
    GH_TOKEN,
    GH_REPO,
    XDG_CACHE_HOME,
    XDG_CONFIG_HOME,
    CLAUDE_CONFIG_DIR,
    TURN,
    SYNC,
    CHECK_KIND,
    CHECK_BASE,
    CHECK_INDEX,
    CHILD_SESSION,
    REMOTE_SESSION,
    GIT_CEILING_DIRECTORIES,
    GIT_INDEX_FILE,
    PATH,
    NO_COLOR,
    TERM,
)


def session_harness() -> str | None:
    return "claude" if CHILD_SESSION.read() == "1" else None


def agent_session() -> bool:
    """Whether an agent runs this process, its session's start hook run or not."""
    return bool(AGENT.read().strip()) or session_harness() is not None


def copy(without: tuple[str, ...] = ()) -> dict[str, str]:
    """The process's environment as a new dict, less the names given."""
    return {name: value for name, value in os.environ.items() if name not in without}
