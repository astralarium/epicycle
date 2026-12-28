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

    def write(self, value: str) -> None:
        """Sets the value in this process's environment, which its children take."""
        os.environ[self.name] = value


class Secret:
    """A token whose text only reveal() gives; elsewhere it shows as its source.
    source: where the token comes from, such as a variable's name.
    fix: what the refusal of a malformed text tells its reader to do."""

    __slots__ = ("_text", "source")

    def __init__(
        self, text: str, source: str, fix: str = "set the token anew, as it was issued"
    ) -> None:
        self._text, self.source = text.strip(), source
        if not (self._text.isascii() and self._text.isprintable()) or " " in self._text:
            problem = "holds a space, a control character or one outside ASCII"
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


INDEX = Variable(
    "EPICYCLE_INDEX",
    "the index page that lists the kit's releases, in the Simple API's JSON form; "
    "it takes no user name or password",
    "https://pypi.org/simple/epicycle/",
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
AGENT = Variable("EPICYCLE_AGENT", "makes a session an agent's; `epc agent env` sets it")
MODELS = Variable(
    "EPICYCLE_MODELS",
    "set in an agent session by `epc agent env`: the model of each agent size, `<size>=<model> …`",
)
GH_TOKEN = TokenVariable(
    "GH_TOKEN",
    "the user's token; default: `gh auth token`, "
    "which an agent session (EPICYCLE_AGENT or CLAUDECODE) always takes",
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
INSTALLED = Variable(
    "EPICYCLE_INSTALLED",
    "set by the installed epc for the kit it runs: its release, empty where it is a checkout",
)
CLAUDECODE = Variable("CLAUDECODE", "set by Claude Code, whose session is an agent's")
CODEX_SESSION_ID = Variable(
    "CODEX_SESSION_ID",
    "set by Codex in its session; read by `epc setup` and `epc agent env`",
)
CODEX_THREAD_ID = Variable(
    "CODEX_THREAD_ID",
    "set by Codex in its session; read by `epc setup` and `epc agent env`",
)
GIT_CEILING_DIRECTORIES = Variable(
    "GIT_CEILING_DIRECTORIES", "git's ceiling folders for the checkout search", listed=False
)
GIT_INDEX_FILE = Variable("GIT_INDEX_FILE", "the index git names to a hook", listed=False)
PATH = Variable("PATH", "the shell's command search path", listed=False)
NO_COLOR = Variable("NO_COLOR", "set, drops the color of a terminal's output", listed=False)
TERM = Variable("TERM", "the terminal's kind; dumb takes no color", listed=False)

VARIABLES = (
    INDEX,
    CACHE,
    GITHUB_API,
    GITHUB_GIT,
    USER,
    AGENT,
    MODELS,
    GH_TOKEN,
    GH_REPO,
    XDG_CACHE_HOME,
    XDG_CONFIG_HOME,
    TURN,
    CHECK_KIND,
    CHECK_BASE,
    CHECK_INDEX,
    INSTALLER,
    INSTALLED,
    CLAUDECODE,
    CODEX_SESSION_ID,
    CODEX_THREAD_ID,
    GIT_CEILING_DIRECTORIES,
    GIT_INDEX_FILE,
    PATH,
    NO_COLOR,
    TERM,
)


def session_harness() -> str | None:
    if CLAUDECODE.read() == "1":
        return "claude"
    if CODEX_SESSION_ID.read() or CODEX_THREAD_ID.read():
        return "codex"
    return None


def agent_session() -> bool:
    """Whether an agent runs this process, its session's start hook run or not."""
    return bool(AGENT.read().strip()) or session_harness() is not None


def copy(without: tuple[str, ...] = ()) -> dict[str, str]:
    """The process's environment as a new dict, less the names given."""
    return {name: value for name, value in os.environ.items() if name not in without}
