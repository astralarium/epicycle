"""`epc setup`: sets up the current folder as a workspace and adopts the workflow in its repos."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import traceback
from collections.abc import Callable
from collections.abc import Collection
from collections.abc import Generator
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from . import agent
from . import body
from . import config
from . import environment
from . import harness
from . import launcher
from . import layout
from . import provider
from . import tracking
from . import workspace
from . import worktree

if TYPE_CHECKING:
    from .workspace import Plan

KIT = Path(__file__).resolve().parents[2]
FEATURE = "chore/epicycle"
GH_INSTALL = "https://cli.github.com"
PYTHON_FLOOR = (3, 9)

EMPTY = "a folder with no entry"
FILES = "a folder of files and no checkout"
CHECKOUTS = "a folder of checkouts"
CLONE = "a lone clone"
BARE = "a bare repo"
LINKED = "a linked worktree outside a workspace"
WORKSPACE = "a workspace"

TAKES = {
    EMPTY: ("dir", "move", "url", "adopt"),
    FILES: ("dir", "move", "url", "adopt"),
    CHECKOUTS: ("dir", "move", "url", "adopt"),
    CLONE: ("url", "adopt"),
    BARE: ("url", "adopt"),
    LINKED: (),
    WORKSPACE: ("move", "url", "adopt"),
}
# The workspace's own entries at its root, the harness's included, which no move takes or targets.
OWN = (
    layout.PRIMARY,
    layout.TASKS,
    layout.VERSIONS,
    layout.CONFIG,
    "AGENTS.md",
    "CLAUDE.md",
    ".claude",
    ".codex",
    ".agents",
    ".ignore",
    ".gitignore",
    ".vscode",
)

ANSWER_KEYS = ("dir", "move", "repos")
REPO_KEYS = ("url", "adopt", "skip_setup")
# The opening of a plan's closing confirmation.
CONFIRM = "Show the user this plan; once"
# The command rerunning --apply, in a line naming no JSON.
AGAIN = "`epc setup --apply` with the same JSON on stdin"
# The command a plan's closing names, printed below it.
PLAN_COMMAND = "the `epc setup --apply` command below"

ISSUE_TITLE = f"`{FEATURE}`: adopt the epicycle workflow"
TASK_TITLE = "Adopt the epicycle workflow"
TASK_LINE = re.compile(
    r"\s*[-*+]\s+(?:\[[ xX]\]\s+(?P<task>\S+)\s+"
    + TASK_TITLE
    + r"|~~(?P<struck>\S+)\s+"
    + TASK_TITLE
    + r"~~):\s*(?P<status>.*)"
)
CANCELLED = "Cancelled: "
ENDED = CANCELLED + "adoption ended"
NOT_PLANNED = "not planned"
# The issue type of the adoption issue, where the host offers it.
ISSUE_TYPE = "Feature"
INSTALLED = "chore: adopt the epicycle workflow"
CHECKED = "chore: set the repo's check"
SETUP_FAILED = '{name}\'s checkout setup failed: `{command}` exited {code}. Fix the error or continue with "skip_setup": true'
CHECK_FAILED = (
    "{name}: `epc check` failed; its output is above. Fix what it names, a failure of the check "
    "by a commit in the task worktree {path}, then run {again}; or drop check from repos.{name}.adopt"
)
HOOK_FAILED = (
    "{name}: the commit's hook failed in the check or a block; its output is above. Fix the failure in "
    "the task worktree {path} and commit, then run {again}; or drop check from repos.{name}.adopt"
)
STALE_BRANCH = (
    f"{{name}}: origin holds {FEATURE} from an earlier adoption; stopped before {{before}}"
)
ISSUES = "open adoption issues {refs}"
UNTITLED = (
    '{name}\'s adoption issue {url} holds no task line titled "{title}"; retitle the line of '
    "{name}#{number}.1 to it, then run {again}"
)
# {refs} names each open adoption issue.
SEVERAL = (
    f"{{refs}} are each titled for {FEATURE}; ask the user which adoption stays, close the others, then run "
    "`epc setup` again"
)
# {reasons} names each repo GitHub leaves unread and why.
UNREAD = "{reasons}; run `epc setup` again once GitHub answers"
# {issues} names each open adoption issue.
ELSEWHERE = (
    "{issues} {verb} open, begun in another workspace; continue {which} there, or on the user's word close "
    "{issue}, then run `epc setup` again"
)
NO_CHECK_NAME = "check"
NO_CHECK_ITEM = "Propose {name}'s check.feature, run at each task's finish"

# A repo's progress in the adoption, in a workspace; None before its task branch.
BRANCH = "branch"  # its task branch, before the install's commit
TASK = "task"  # its task branch holding the install's commit, before it reaches the feature branch
SQUASHED = "squashed"  # its feature branch holding epicycle.json, before its PR
OPEN = "open"  # its PR, open
CLOSED = "closed"  # its PR, closed unmerged
MERGED = "merged"  # its default branch holds epicycle.json on the host; its primary lacks it
ADOPTED = "adopted"  # its primary checkout holds epicycle.json
ENDING = "ending"  # its adoption issue open, its task line struck: --end stopped before the issue's close
# The stages past setup's part, which the deliver skill takes on.
DELIVERS = (TASK, SQUASHED, OPEN)

# A repo's status, beside its place in the adoption: the workflow set up, adoptable,
# or unmanaged and why.
SET_UP = "epicycle workflow set up"
NOT_SET_UP = "epicycle workflow not set up"
UNMANAGED = "unmanaged: "
FORK = f"{UNMANAGED}a fork"
NO_WRITE = f"{UNMANAGED}no write access"
OFF_GITHUB = f"{UNMANAGED}origin off GitHub"
NOT_FOUND = f"{UNMANAGED}not found on GitHub"
NO_ORIGIN = "no origin"
SKIPPED = "{name}: {why}; skipped"
# What plain setup prints of a workspace whose default plan holds no step and asks no question.
NOTHING = "nothing to do"


CLOSED_PR = "PR {url} closed unmerged"
REOPEN_ITEM = "run `gh pr reopen {url}`, or tell the agent to end {name}'s adoption"

# A repo's progress at each adoption stage as plain setup names it, in the form Repo.filled takes.
PROGRESS = {
    BRANCH: "task branch {branch}, epc install pending",
    TASK: "task branch {branch}",
    SQUASHED: f"task committed onto {FEATURE}, PR pending",
    OPEN: "PR {url} open",
    CLOSED: CLOSED_PR,
    MERGED: "merged, waiting for epc sync",
    ENDING: "ending; run `{end}` again",
}
WHY = {
    FORK: "{name} is a fork",
    NO_WRITE: "the gh login holds no write access to {name}",
    OFF_GITHUB: "{name}'s origin is off GitHub",
    NOT_FOUND: "{name} is not found on GitHub",
    NO_ORIGIN: "{name} has no origin",
    SET_UP: "{name} has the epicycle workflow set up",
    PROGRESS[MERGED]: "{name}: " + PROGRESS[MERGED],
}
SYNC_STEP = "merged; epc sync"

# The closing's step once setup's part is done and each adoption task finished.
DELIVER = f"run the deliver skill on {FEATURE}; after the merges, run `epc setup`"
# The closing's step once setup's part is done while an adoption task waits to finish.
REVIEW_DELIVER = (
    f"run the deliver skill on {FEATURE} from the review of each adoption task; after the merges, run "
    "`epc setup`"
)

# setup's modes beside --end: plain, --plan, --apply.
ASK, PLAN, APPLY = "ask", "plan", "apply"
# Plain setup's closing: with questions; the command each of its other closings runs.
ASK_LINE = "Ask the user all of them in one message, then run `epc setup --plan` with the answers as JSON on stdin."
ASK_COMMAND = "`epc setup --plan` with the default answers as JSON on stdin"

# The text setup reads of the lines of epc doctor, each beside the line it stands for.
DOCTOR = {
    "prefix": re.compile(r"epc doctor: "),  # report: each notice, problem and the result
    "failed": re.compile(r"[0-9]+ failed"),  # report: the count of problems
    "ok": re.compile(r" ok$"),  # report: the result where none failed
    "sync": re.compile(r"epc sync"),  # unused_versions, moved_worktrees: their fix, epc sync
    "install": re.compile(
        r"epc install` at the workspace root"
    ),  # workspace_pin_problems, the stale harness
    "differs": re.compile(
        r"Settings >"
    ),  # settings_lines: a setting differing from the kit's, its place
    "unread": re.compile(
        r"settings (are )?unread"
    ),  # repo_settings, unread_lines: settings left unread
    "admin": re.compile(
        r"admin access reads these settings"
    ),  # unread_lines: settings unread for want of admin access
    "no check": re.compile(r"holds no check"),  # config.no_check: a repo without a check
    # workspace_doctor: an unmanaged repo's missing conventions note, the deliver skill's to write
    "no note": re.compile(r"lacks its conventions note "),
    "not installed": re.compile(r"the agents' app \S+ is not installed on "),  # agent.not_installed
    "secret": re.compile(
        r"'s Actions secret .*; move the secret to an environment"
    ),  # provider's secret_line
}
# (command, the doctor line it fixes): the fixes --apply runs at the root.
FIXES = (("epc sync", DOCTOR["sync"]), ("epc install", DOCTOR["install"]))

# (agent, front end) -> (the step resuming this conversation in the workspace folder {ws},
# whether it names {ws}).
RESUMES = {
    ("claude", "cli"): ("exit and run `claude --continue` in {ws}", True),
    ("claude", "vscode"): (
        "reload the window and reopen this conversation from the Claude Code panel's Session history",
        False,
    ),
    ("claude", "desktop"): ("reopen this conversation in the Code tab", False),
    ("codex", None): ("exit and run `codex resume --last` in {ws}", True),
}


class Failure(Exception):
    """The message is the user-facing reason; the command exits 1."""


class Stopped(Exception):
    """A stop of --apply at a failing step, its one line; the command exits 0."""


class Refused(Exception):
    """A host write refused; the message names what went unwritten."""

    def __init__(self, what: str, error: provider.HostError, gone: str | None = None) -> None:
        super().__init__(what)
        self.what = what  # what went unwritten
        self.error = error  # the HostError
        self.gone = gone  # the fix of a 410


@contextlib.contextmanager
def writing(what: str, gone: str | None = None) -> Generator[None]:
    try:
        yield
    except provider.HostError as error:
        raise Refused(what, error, gone) from None


def refused_line(error: Exception, rerun: str) -> str:
    if not isinstance(error, Refused):
        return f"{error}; run {rerun}"
    fix = f"{error.gone}, then " if error.gone and error.error.status == 410 else ""
    return f"{error.what} went unwritten: {error.error}; {fix}run {rerun}"


def front_end(env: dict[str, str] | None) -> tuple[str | None, str | None]:
    """(agent, front end) of the session running setup, read from the environment:
    ("claude", cli, vscode or desktop), ("codex", None), else (None, None)."""
    found = harness.session_harness(env)
    if found == "claude":
        entry = environment.CLAUDE_CODE_ENTRYPOINT.read(env)
        return "claude", {"claude-vscode": "vscode", "claude-desktop": "desktop"}.get(entry, "cli")
    return (found, None) if found else (None, None)


def resume_step(env: dict[str, str] | None, ws: Path) -> tuple[str, bool] | None:
    """(the step resuming this conversation in the workspace folder ws, whether it names ws);
    None for an unknown agent."""
    found = RESUMES.get(front_end(env))
    return found and (found[0].format(ws=ws), found[1])


@dataclass
class Answers:
    dir: str | None = None  # the workspace's folder; None where the JSON names none
    repos: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # name -> {"url", "adopt": false | <part of epicycle.json>, "skip_setup"}
    move: dict[str, str] = field(
        default_factory=dict
    )  # entry beside the checkouts -> its path in the workspace

    @property
    def adopted(self) -> list[str]:
        return [name for name, entry in self.repos.items() if isinstance(entry.get("adopt"), dict)]

    def adopting(self, name: str) -> dict[str, Any]:
        held = self.repos.get(name, {}).get("adopt")
        return held if isinstance(held, dict) else {}

    def skips_setup(self, name: str) -> bool:
        return self.repos.get(name, {}).get("skip_setup") is True

    @property
    def urls(self) -> dict[str, str]:
        return {name: entry["url"] for name, entry in self.repos.items() if entry.get("url")}

    def data(self) -> dict[str, object]:
        return {
            **({} if self.dir is None else {"dir": self.dir}),
            **({"move": self.move} if self.move else {}),
            "repos": self.repos,
        }

    def json(self) -> str:
        return json.dumps(self.data())


def adopt_problems(adopt: dict[str, Any]) -> list[str]:
    found = config.problems(adopt)
    return found + [
        f"{key} is the pin `epc install` writes; drop {key}" for key in config.PIN if key in adopt
    ]


def answers_of(text: str) -> Answers:
    try:
        data = json.loads(text)
    except ValueError as error:
        raise Failure(
            f"the answers on stdin are no JSON: {error}; pass one object, as `epc setup` prints the "
            "answers"
        ) from None
    if not isinstance(data, dict):
        raise Failure(
            "the answers on stdin are no JSON object; pass one object, as `epc setup` prints the answers"
        )
    for key in data:
        if key not in ANSWER_KEYS:
            raise Failure(f"unknown key {key}; the answers hold dir, move and repos")
    folder = data.get("dir")
    if folder is not None and not config.non_empty(folder):
        raise Failure("dir is no path; set dir to the workspace's folder")
    moves = data.get("move", {})
    if not isinstance(moves, dict):
        raise Failure("move is no object; map each entry's name to its path in the workspace")
    for entry, target in moves.items():
        if not entry or "/" in entry or entry in (".", ".."):
            raise Failure(f"move.{entry} is no entry's name; name an entry of the folder")
        if not config.non_empty(target) or Path(target).is_absolute() or ".." in Path(target).parts:
            raise Failure(
                f"move.{entry} lies outside the workspace; give a path relative to its folder"
            )
    repos = data.get("repos", {})
    if not isinstance(repos, dict):
        raise Failure("repos is no object; map each repo's name to its answers")
    keys = ", ".join(REPO_KEYS)
    for name, entry in repos.items():
        if not config.names_repo_folder(name):
            raise Failure(f"repos.{name} is no repo name; a name takes {config.REPO_NAME_RULE}")
        if not isinstance(entry, dict):
            raise Failure(f"repos.{name} is no object; make repos.{name} an object of {keys}")
        for key in entry:
            if key not in REPO_KEYS:
                raise Failure(f"unknown key repos.{name}.{key}; a repo's answers hold {keys}")
        if "url" in entry and not config.non_empty(entry["url"]):
            raise Failure(f"repos.{name}.url is empty; give the repo's URL")
        adopt = entry.get("adopt", {})
        if adopt is not False and not isinstance(adopt, dict):
            raise Failure(
                f"repos.{name}.adopt is neither false nor an object; set it false or to {layout.CONFIG}'s "
                "keys"
            )
        found = adopt_problems(adopt) if isinstance(adopt, dict) else []
        if found:
            raise Failure(f"repos.{name}.adopt: " + "; ".join(found))
        if entry.get("skip_setup", True) is not True:
            raise Failure(
                f"repos.{name}.skip_setup is {json.dumps(entry['skip_setup'])}; set skip_setup true or "
                "drop the key"
            )
    return Answers(folder, {name: dict(entry) for name, entry in repos.items()}, dict(moves))


def read_answers(mode: str) -> Answers:
    """The Answers on stdin, read to its end.
    Refuses a terminal or an empty stdin, naming the heredoc."""
    stream = sys.stdin
    text = "" if stream is None or stream.closed or stream.isatty() else stream.read()
    if not text.strip():
        source = "the JSON `epc setup --plan` prints" if mode == "apply" else "the JSON"
        raise Failure(
            f"--{mode} reads the answers as JSON on stdin; pass {source} in a heredoc: "
            f"`epc setup --{mode} <<'EOF'`, the JSON, then `EOF`"
        )
    return answers_of(text)


def commands_of(
    data: dict[str, Any],
) -> tuple[str | None, str | None, str | None, dict[str, str]] | None:
    """(check.commit, check.feature, check.pr, checkout) of a parsed epicycle.json;
    None where it breaks the schema."""
    try:
        held = config.Config(data)
    except config.ConfigError:
        return None
    return held.check_commit, held.check_feature, held.check_pr, held.checkout


def adopt_commands(adopt: dict[str, Any]) -> tuple[str | None, str | None]:
    """(check, checkout setup) of an adopt object, the check its check.feature, else its
    check.commit, else its check.pr; None for each it lacks."""
    try:
        held = config.Config(adopt)
    except config.ConfigError:
        return None, None
    check = held.check_feature or held.check_commit or held.check_pr
    return check, held.checkout.get("setup")


class Host:
    """GitHub as setup reads it: gh on PATH past the shim's folder.
    A Session where a token is at hand: the agents' app's, else the user's for a broken app,
    which the prerequisites name.
    user_session is the user's Session; it reads a repo's write access,
    which an installation token's answer leaves false."""

    def __init__(self) -> None:
        self.gh = shutil.which("gh", path=provider.cli_env()["PATH"]) is not None
        self.github = provider.PROVIDERS[0]
        try:
            self.session = provider.session_of(self.github)
            assert self.session.tokens is not None
            self.user_session = provider.Session(self.github, self.session.tokens.user_token())
        except provider.HostError:
            try:
                self.session = self.user_session = provider.user_session(self.github)
            except provider.HostError:
                self.session = self.user_session = None

    def offer(self, url: str | None) -> tuple[str | None, str | None]:
        """(the status of the repo at url that takes no adoption offer, why the host went unread),
        each None where none holds: no origin, off GitHub, a fork, no write access, not found,
        its default branch already holding epicycle.json."""
        if not url:
            return NO_ORIGIN, None
        host, name = provider.provider(url)
        if host is None:
            return OFF_GITHUB, None
        assert name is not None
        assert self.session is not None and self.user_session is not None
        try:
            data = self.user_session.repo(name)
            if host.fork(data):
                return FORK, None
            if not host.pushes(data):
                return NO_WRITE, None
            branch = host.default_branch(data)
            if branch and self.session.holds(name, layout.CONFIG, branch):
                return SET_UP, None
        except provider.HostError as error:
            if error.status == 404:
                return NOT_FOUND, None
            return None, f"repo is unread on GitHub: {error}"
        return None, None

    def adoption(self, url: str | None) -> tuple[Adoption | None, str | None, tuple[str, ...]]:
        """(the open adoption issue in the GitHub repo at url, why its issues went unread,
        the refs of its open adoption issues: each core author's issue titled for FEATURE);
        the issue is None where none or more than one is open.
        A repo GitHub does not find holds none."""
        host, name = provider.provider(url or "")
        if host is None:
            return None, None, ()
        assert name is not None and self.session is not None
        try:
            found = [
                item
                for item in self.session.open_issues(name)
                if tracking.title_branch(item.title) == FEATURE
                and self.session.trusted(name, item.author)
            ]
        except provider.HostError as error:
            if error.status != 404:
                return None, f"adoption issues are unread on GitHub: {error}", ()
            return None, None, ()
        refs = tuple(item.reference for item in sorted(found, key=lambda item: item.number))
        return (Adoption.of(found[0]) if len(found) == 1 else None), None, refs

    def pull(self, url: str | None) -> tuple[provider.Details | None, str | None]:
        """(the newest PR of the adoption feature in the GitHub repo at url,
        why its PRs went unread), each None where none holds."""
        host, name = provider.provider(url or "")
        if host is None:
            return None, None
        assert name is not None and self.session is not None
        try:
            found = self.session.head_pulls(name, FEATURE)
        except provider.HostError as error:
            return None, f"PRs are unread on GitHub: {error}"
        return (found[-1] if found else None), None


def prerequisite_lines(
    host: Host, cwd: Path, python: tuple[int, ...] = tuple(sys.version_info[:2])
) -> list[str]:
    """One status line per prerequisite missing or too old, each naming its fix.
    bin/epc refuses a git below config.GIT_FLOOR first."""
    floor = ".".join(map(str, PYTHON_FLOOR))
    out = []
    if python < PYTHON_FLOOR:
        out.append(
            f"python3: {'.'.join(map(str, python))}, below {floor}; install Python {floor} or later"
        )
    return out + list(filter(None, [gh_line(host), agent.app_problem(cwd)]))


def gh_line(host: Host) -> str | None:
    if not host.gh:
        return f"gh: not found; install gh from {GH_INSTALL}, then run `gh auth login`"
    try:
        if host.session is not None and host.session.token_user is not None:
            return None
    except provider.HostError as error:
        if error.status != 401:
            return f"gh: its login went unread: {error}; run `epc setup` again once GitHub answers"
    return "gh: logged out; run `gh auth login`"


def web_url(details: provider.Details) -> str:
    return f"https://github.com/{details.repo}/{'pull' if details.kind == 'pr' else 'issues'}/{details.number}"


def adoption_task(text: str) -> tuple[str | None, str]:
    """(task id, status) of the adoption task's line of an adoption issue's body,
    a struck line included; (None, "") without one."""
    lines = body.lines_of(text)[0]
    for line in (lines[index] for index in body.unfenced(lines)):
        match = TASK_LINE.fullmatch(line)
        if match:
            return match["task"] or match["struck"], match["status"].strip()
    return None, ""


@dataclass
class Adoption:
    issue: provider.Details
    task: str | None  # its adoption task's id; None without its line
    status: str

    @classmethod
    def of(cls, issue: provider.Details) -> Adoption:
        return cls(issue, *adoption_task(issue.body))

    @property
    def url(self) -> str:
        return web_url(self.issue)

    @property
    def ended(self) -> bool:
        return self.status.startswith(CANCELLED)


@dataclass
class Repo:
    name: str
    url: str | None  # its origin
    local: bool  # cloned here; a repo yet to clone takes no check
    skip: str | None = None  # its status where it takes no adoption offer
    unread: str | None = (
        None  # what the host left unread and why, its subject left out: "PRs are unread on GitHub: …"
    )
    primary: Path | None = None  # its primary checkout, in a workspace
    stage: str | None = None  # its progress in the adoption, in a workspace
    pull: provider.Details | None = None  # its adoption PR
    task: str | None = None
    adoption: Adoption | None = None  # its open Adoption; None where none or two or more are open
    issues: tuple[str, ...] = ()  # the refs of its open adoption issues; several stop setup
    workspace: layout.Workspace | None = None  # the workspace holding the repo
    remote: bool | None = (
        None  # whether its origin holds the adoption's feature branch; None until read
    )
    added: bool = False  # given a url, the workspace yet to add it

    @property
    def offered(self) -> bool:
        return self.skip is None

    @property
    def origin(self) -> str:
        """The url of a repo offered adoption."""
        assert self.url is not None
        return self.url

    @property
    def task_branch(self) -> str | None:
        return worktree.task_branch(FEATURE, self.task) if self.task else None

    @property
    def task_worktree(self) -> Path:
        assert self.workspace is not None
        return layout.path(self.workspace, self.name, FEATURE, self.task)

    def filled(self, text: str) -> str:
        """text with {name}, {url} (its PR),
        {branch} (its task branch) and {end} (the command ending its adoption) filled in."""
        return text.format(
            name=self.name,
            url=web_url(self.pull) if self.pull else None,
            branch=self.task_branch,
            end=end_command(self.name),
        )

    def progress(self) -> str | None:
        return self.filled(PROGRESS[self.stage]) if self.stage in PROGRESS else None

    @property
    def several(self) -> bool:
        return len(self.issues) > 1

    def line(self) -> str:
        where = f" ({self.url})" if self.url else ""
        issue = f"adoption issue {self.adoption.url}" if self.adoption else None
        issues = ISSUES.format(refs=joined(self.issues)) if self.several else None
        unread = f"its {self.unread}" if self.unread else None
        status = (
            "; ".join(filter(None, (self.progress() or self.skip, unread, issues, issue)))
            or NOT_SET_UP
        )
        return f"{self.name}{where}: {status}"


@dataclass
class State:
    """The folder setup runs in, outside a workspace.

    kind     one of the States
    folder   where setup runs
    plan     the convert Plan; None where nothing converts yet
    repos    the repos the workspace holds once built
    convert  the epc convert command the plan runs
    primary  a linked worktree's primary checkout
    others   the folder's other entries, dotfiles and the workspace's own aside
    top      the checkout's top, where folder sits in a checkout

    In a workspace, folder is its root, and:
    workspace  its layout.Workspace
    doctor     the pinned release's Doctor
    update     the newest release, where the workspace's pin predates it
    """

    kind: str
    folder: Path
    plan: Plan | None = None
    convert: str = "epc convert --worktrees"
    repos: list[Repo] = field(default_factory=list)
    primary: Path | None = None
    others: list[str] = field(default_factory=list)
    top: Path | None = None
    workspace: layout.Workspace | None = None
    doctor: Doctor | None = None
    update: str | None = None

    @property
    def home(self) -> Path:
        return self.top or self.folder


def entries(folder: Path) -> list[str]:
    return sorted(entry.name for entry in folder.iterdir())


def checkout_folders(folder: Path, held: list[Path]) -> set[str]:
    names = {found.name for found in held if found.parent == folder}
    return names | (
        {layout.PRIMARY}
        if any(found.parent == folder / layout.PRIMARY for found in held)
        else set()
    )


def linked_primary(top: Path) -> Path | None:
    gitdir = layout.gitdir_of(top)
    if gitdir is None or not layout.is_linked(gitdir):
        return None
    common = layout.common_dir(gitdir)
    return common.parent if common.name == ".git" else None


def target_dir(folder: Path, answers: Answers) -> str | None:
    if answers.dir is None or (folder / answers.dir).resolve() == folder.resolve():
        return None
    return answers.dir


def examine(folder: Path, answers: Answers) -> State:
    top = layout.checkout_root(folder)
    common = workspace.bare_common(top, folder)
    if top is not None and common is None and not workspace.is_primary(top):
        primary = linked_primary(top)
        if primary is not None:
            return State(LINKED, folder, primary=primary)
    if common is not None or top is not None:
        return State(
            BARE if common is not None else CLONE, folder, plan=in_place_plan(folder), top=top
        )
    names = entries(folder)
    if not names:
        return State(EMPTY, folder)
    held = workspace.held_checkouts(folder)
    bares = bare_folders(folder)
    if not held and not bares:
        return State(
            FILES,
            folder,
            others=[name for name in names if not name.startswith(".") and name not in OWN],
        )
    kept = checkout_folders(folder, held + bares)
    others = [
        name for name in names if not name.startswith(".") and name not in kept and name not in OWN
    ]
    target = target_dir(folder, answers)
    if target is None:
        return State(CHECKOUTS, folder, plan=in_place_plan(folder), others=others)
    paths = [os.path.relpath(found, folder) for found in held]
    command = shlex.join(["epc", "convert", "--worktrees", *paths, "--dir", target])
    specs = [workspace.spec(path, url=False) for path in paths]
    plan = workspace.Plan(*workspace.joined(specs, target, folder), worktrees=True, rerun=command)
    plan.refusals = list(
        {
            str(refusal): refusal for refusal in [*workspace.bare_in_folder(folder), *plan.refusals]
        }.values()
    )
    return State(CHECKOUTS, folder, plan=plan, convert=command, others=others)


def bare_folders(folder: Path) -> list[Path]:
    primary = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    held += [] if workspace.is_primary(primary) else layout.subfolders(primary, dot=False)
    return [
        sub
        for sub in held
        if workspace.bare_common(sub if (sub / ".git").exists() else None, sub) is not None
    ]


def in_place_plan(folder: Path) -> Plan:
    root, moves, refused = workspace.in_place(folder)
    return workspace.Plan(
        root, None, moves, refused, worktrees=True, rerun="epc convert --worktrees"
    )


@dataclass
class Doctor:
    problems: list[str]
    notices: list[str]
    # the unmanaged repos' primary folders, which adoption gives a check
    unmanaged: list[str] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)  # each repo's name by its primary folder
    # the repos whose missing installation of the agents' app the plan names itself
    installs: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.problems

    def fixes(self) -> list[str]:
        lines = self.problems + self.notices
        return [command for command, named in FIXES if any(named.search(line) for line in lines)]

    def fixed(self, line: str) -> bool:
        return any(named.search(line) for _, named in FIXES)

    def adopts(self, line: str) -> bool:
        """Whether line names an unmanaged repo's missing check,
        which its adopt object's check answers."""
        return line.split(":", 1)[0] in self.unmanaged and bool(DOCTOR["no check"].search(line))

    def items(self) -> list[str]:
        """The lines no fix covers, settings lines,
        unmanaged repos' missing checks and conventions notes,
        secrets and the agents' app's installations aside, each the agent's item."""
        return [
            line
            for line in self.problems + self.notices
            if not self.fixed(line)
            and not self.on_settings(line)
            and not self.adopts(line)
            and not DOCTOR["no note"].search(line)
            and not DOCTOR["secret"].search(line)
            and not DOCTOR["not installed"].search(line)
        ]

    def secrets(self) -> list[str]:
        return [line for line in self.notices if DOCTOR["secret"].search(line)]

    @staticmethod
    def on_settings(line: str) -> bool:
        return bool(DOCTOR["differs"].search(line) or DOCTOR["unread"].search(line))

    def repos_of(self, *patterns: str) -> list[str]:
        folders = (
            line.split(":", 1)[0]
            for line in self.notices
            if all(DOCTOR[pattern].search(line) for pattern in patterns)
        )
        return list(dict.fromkeys(self.names.get(folder, folder) for folder in folders))

    def unread(self) -> list[str]:
        return self.repos_of("unread", "admin")

    def settings(self) -> list[str]:
        unread = self.unread()
        return [name for name in self.repos_of("differs") if name not in unread]

    def user_items(self) -> list[str]:
        return (
            [
                f"apply {name}'s repository settings: run `epc doctor --fix`"
                for name in self.settings()
            ]
            + [
                f"{name}'s settings unread without admin access: an admin runs `epc doctor --fix`"
                for name in self.unread()
            ]
            + self.secrets()
        )

    def shown(self) -> list[str]:
        """The lines setup relays: each but an unmanaged repo's missing check and conventions note,
        settings left unread for a reason other than admin access,
        and the missing installations the plan names."""
        return [
            line
            for line in self.problems + self.notices
            if not self.adopts(line)
            and not DOCTOR["no note"].search(line)
            and (not DOCTOR["unread"].search(line) or DOCTOR["admin"].search(line))
            and not (
                DOCTOR["not installed"].search(line)
                and self.names.get(line.split(":", 1)[0]) in self.installs
            )
        ]

    @property
    def pending(self) -> bool:
        return bool(
            self.fixes() or self.items() or self.settings() or self.unread() or self.secrets()
        )


def runs_here(held: layout.Workspace, tree: Path) -> bool:
    """Whether this process stands in for the kit at tree, which held pins.
    A pin of main spawns its kit: setup's epc sync can move that kit past the modules loaded here.
    """
    return held.version != layout.MAIN and launcher.same_kit(tree, KIT)


def called(label: str, command: Callable[[], int]) -> int:
    """The exit status of an epc command run in this process,
    its errors printed as the command's own process prints them."""
    try:
        return command()
    except (config.ConfigError, workspace.Failure, launcher.Failure, layout.LayoutError) as error:
        for line in filter(None, str(error).splitlines()):
            print(f"epc {label}: {line}", file=sys.stderr)
    except Exception:
        traceback.print_exc()
    return 1


def doctor_here(root: Path) -> tuple[int, str, str]:
    """(exit status, stdout, stderr) of epc doctor at root, run in this process."""
    from . import doctor

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = called("doctor", lambda: doctor.report(*doctor.doctor(Path(root))))
    return status, out.getvalue(), err.getvalue()


def run_doctor(held: layout.Workspace) -> Doctor:
    try:
        tree = launcher.pinned_tree(held)
    except launcher.Failure as error:
        return Doctor([str(error)], [])
    if runs_here(held, tree):
        status, stdout, stderr = doctor_here(held.root)
    else:
        env = environment.copy(without=(launcher.INSTALLER,))
        run = subprocess.run(
            [str(tree / launcher.COMMAND), "doctor"],
            cwd=held.root,
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        status, stdout, stderr = run.returncode, run.stdout, run.stderr

    prefix = DOCTOR["prefix"]
    errors = [line for line in stderr.splitlines() if line.strip()]
    if status != 0 and (not errors or any(not prefix.match(line) for line in errors)):
        return Doctor([f"epc doctor exited {status}" + (f": {errors[-1]}" if errors else "")], [])
    problems = [line[match.end() :] for line in errors if (match := prefix.match(line))]
    problems = [line for line in problems if not DOCTOR["failed"].fullmatch(line)]
    notices = [
        line[match.end() :] if (match := prefix.match(line)) else line
        for line in stdout.splitlines()
        if line.strip() and not DOCTOR["ok"].search(line)
    ]
    return Doctor(problems, notices)


def running_release() -> str | None:
    """The release of the kit tree running setup: a workspace's version folder,
    or a cache folder of a commit the cache lists as a release; None for any other tree."""
    tree = Path(__file__).resolve().parents[2]
    if tree.parent.name == layout.VERSIONS and launcher.RELEASE.fullmatch(tree.name):
        return tree.name
    if not launcher.COMMIT.fullmatch(tree.name):
        return None
    releases = launcher.Releases()
    prefix = releases.tag_entry("")[: -len(".commit")]
    try:
        found = list(releases.cache.glob(f"{prefix}*.commit"))
    except OSError:
        return None
    for entry in found:
        version = entry.name[len(prefix) : -len(".commit")]
        try:
            if (
                launcher.RELEASE.fullmatch(version)
                and entry.read_text(encoding="utf-8").strip() == tree.name
            ):
                return version
        except (OSError, UnicodeDecodeError):
            continue
    return None


def examine_workspace(root: Path, host: Host) -> tuple[State, list[Repo]]:
    held = layout.read_workspace(root)
    origins = {
        name: entry.get("remotes", {}).get("origin") if isinstance(entry, dict) else None
        for name, entry in held.repos.items()
    }
    running = running_release()
    pinned = launcher.release_key(held.version)
    update = running if pinned and running and pinned < launcher.release_order(running) else None
    state = State(WORKSPACE, Path(root), workspace=held, doctor=run_doctor(held), update=update)
    repos = [workspace_repo(state, name, origins[name], host) for name in held.repos]
    assert state.doctor is not None
    state.doctor.unmanaged = [
        os.path.relpath(repo.primary, state.folder)
        for repo in repos
        if repo.stage != ADOPTED and repo.primary
    ]
    state.doctor.names = {
        os.path.relpath(repo.primary, state.folder): repo.name for repo in repos if repo.primary
    }
    return state, repos


def reread(held: Path, host: Host) -> tuple[State, list[Repo]]:
    """The State and Repos of the workspace held, read again; stops where stop_at_issues does."""
    state, repos = examine_workspace(held, host)
    stop_at_issues(state, repos)
    return state, repos


def stop_at_issues(state: State, repos: list[Repo]) -> None:
    """Prints the state and stops at the first kind found, naming each repo:
    several open adoption issues; issues or PRs GitHub leaves unread;
    an adoption begun in another workspace in a repo it converts or adds, not set up."""
    held = [ref for repo in repos if repo.several for ref in repo.issues]
    unread = [repo for repo in repos if repo.unread]
    elsewhere = [
        repo
        for repo in repos
        if repo.offered and repo.workspace is None and repo.adoption is not None
    ]
    if held or unread or elsewhere:
        print("\n".join(found_lines(state, repos)), flush=True)
    if held:
        raise Failure(SEVERAL.format(refs=joined(held)))
    if unread:
        raise Failure(
            UNREAD.format(reasons="; ".join(f"{repo.name}'s {repo.unread}" for repo in unread))
        )
    if elsewhere:
        one = len(elsewhere) == 1
        raise Failure(
            ELSEWHERE.format(
                issues=joined(
                    [
                        f"{repo.name}'s adoption issue {repo.adoption.url}"
                        for repo in elsewhere
                        if repo.adoption
                    ]
                ),
                verb="is" if one else "are",
                which="the adoption" if one else "each adoption",
                issue="the issue" if one else "its issue",
            )
        )


def joined(refs: Sequence[str]) -> str:
    return " and ".join([", ".join(refs[:-1]), refs[-1]] if len(refs) > 1 else refs)


def workspace_repo(state: State, name: str, url: str | None, host: Host) -> Repo:
    assert state.workspace is not None
    primary = layout.path(state.workspace, name)
    local = (primary / ".git").exists()
    if local and (primary / layout.CONFIG).is_file():
        return read_issues(
            Repo(
                name, url, local, SET_UP, primary=primary, stage=ADOPTED, workspace=state.workspace
            ),
            host,
        )
    repo = read_repo(name, url, local, host, primary=primary, workspace=state.workspace)
    if repo.skip == SET_UP:
        repo.stage, repo.skip = MERGED, PROGRESS[MERGED]
    adoption = repo.adoption
    if adoption is None:
        if repo.offered and repo.stage is None and remote_branch(repo):
            read_pull(repo, host)
        return repo
    repo.task = adoption.task
    read_pull(repo, host)
    if adoption.ended and repo.stage != MERGED:
        repo.stage = ENDING
        return repo
    if repo.pull is not None and repo.pull.state == "closed" and not owned(repo, repo.pull):
        repo.pull = None
    if repo.pull is not None:
        repo.stage = {"merged": MERGED, "closed": CLOSED}.get(repo.pull.state, OPEN)
    elif local and holds(repo, f"refs/heads/{FEATURE}"):
        repo.stage = SQUASHED
    elif repo.task and local and worktree.has_ref(primary, f"refs/heads/{repo.task_branch}"):
        repo.stage = TASK if holds(repo, f"refs/heads/{repo.task_branch}") else BRANCH
    return repo


def read_repo(name: str, url: str | None, local: bool, host: Host, **fields: Any) -> Repo:
    return read_issues(Repo(name, url, local, *host.offer(url), **fields), host)


def read_issues(repo: Repo, host: Host) -> Repo:
    if repo.skip in (None, SET_UP) and repo.unread is None:
        repo.adoption, repo.unread, repo.issues = host.adoption(repo.url)
    return repo


def read_pull(repo: Repo, host: Host) -> None:
    repo.pull, unread = host.pull(repo.url)
    repo.unread = repo.unread or unread


def read_repos(state: State, answers: Answers, host: Host) -> list[Repo]:
    out = []
    for move in state.plan.moves if state.plan is not None else ():
        assert state.plan is not None
        out.append(
            read_repo(move.name, state.plan.remotes.get(move.name, {}).get("origin"), True, host)
        )
    named = {repo.name for repo in out}
    out += [
        Repo(path.name, None, True, NO_ORIGIN)
        for path in unoriginal(state)
        if path.name not in named
    ]
    root = built_root(state, answers)
    named |= {repo.name for repo in out} | set(layout.read_workspace(root).repos if root else ())
    return out + url_repos(named, answers, host)


def unoriginal(state: State) -> list[Path]:
    if state.kind == CLONE:
        assert state.top
        held = [state.top]
    elif state.kind == CHECKOUTS:
        held = workspace.held_checkouts(state.folder)
    else:
        held = []
    return [
        path for path in held if workspace.read_git("remote", "get-url", "origin", cwd=path) is None
    ]


def url_repos(held: Collection[str], answers: Answers, host: Host) -> list[Repo]:
    return [
        read_repo(name, url, False, host, added=True)
        for name, url in answers.urls.items()
        if name not in held
    ]


def built_root(state: State, answers: Answers) -> Path | None:
    root = workspace_root(state, answers)
    return (
        root.resolve()
        if root is not None and layout.find_workspace(root) == root.resolve()
        else None
    )


def workspace_root(state: State, answers: Answers) -> Path | None:
    if state.kind == WORKSPACE:
        return state.folder
    if state.kind in (EMPTY, FILES, CHECKOUTS):
        target = target_dir(state.folder, answers)
        return state.folder if target is None else Path(os.path.normpath(state.folder / target))
    return state.plan.root if state.plan is not None else None


def refusals(state: State) -> list[workspace.Refusal]:
    return list(state.plan.refusals) if state.plan is not None else []


def refusal_lines(found: list[workspace.Refusal]) -> list[str]:
    return [
        f"refused: {refusal} (the {'user' if refusal.user else 'agent'}'s fix)" for refusal in found
    ]


def candidates(repos: list[Repo]) -> list[Repo]:
    return [repo for repo in repos if repo.offered]


def default_adopt(repos: list[Repo]) -> list[str]:
    """The repos adopt defaults to: every repo offered, its adoption ending aside,
    and each whose adoption merged."""
    return [
        repo.name
        for repo in repos
        if (repo.offered and repo.stage != ENDING)
        or (repo.adoption is not None and repo.stage == MERGED)
    ]


def progressed(repos: list[Repo]) -> list[str]:
    return [repo.name for repo in repos if repo.stage in (MERGED, ADOPTED)]


def adopt_question(repo: Repo) -> tuple[str, str, str]:
    """(text, default, key) of the question whether to adopt repo."""
    return (
        f"Adopt the epicycle workflow in {repo.name}, or leave it unmanaged",
        "adopt ({})",
        f"repos.{repo.name}.adopt",
    )


def asks_url(state: State) -> bool:
    return state.workspace is None or not state.workspace.repos


def questions(state: State, repos: list[Repo]) -> list[tuple[str, str, str]]:
    out = []
    if asks_url(state):
        out.append(
            (
                "The URL of each repo to clone into the workspace, by its name",
                "none",
                "repos.<name>.url",
            )
        )
        out.append(
            (
                "Adopt the epicycle workflow in each repo cloned from a URL, or leave it unmanaged",
                "adopt ({}) where it can",
                "repos.<name>.adopt",
            )
        )
    asked = [repo for repo in candidates(repos) if repo.adoption is None]
    offered = [
        repo
        for repo in candidates(repos)
        if repo in asked or (repo.adoption is not None and repo.stage in (None, BRANCH))
    ]
    for repo in offered:
        if repo in asked:
            out.append(adopt_question(repo))
        if not repo.local or repo.stage not in (None, BRANCH, TASK):
            continue
        out.append(
            (
                f"{repo.name}'s check: a command run from its root at each task's finish; propose one from "
                "its CI, scripts and docs",
                "none",
                f"repos.{repo.name}.adopt.check.feature",
            )
        )
        out.append(
            (
                f"{repo.name}'s checkout setup: a command run in each new checkout; propose one from its docs",
                "none",
                f"repos.{repo.name}.adopt.checkout.setup",
            )
        )
    if "move" in TAKES[state.kind]:
        out += [
            (
                f"Where to move {entry}, a path in the workspace, or leave it where it is",
                "it stays",
                f"move.{entry}",
            )
            for entry in state.others
        ]
    if "dir" in TAKES[state.kind]:
        out.append(("The workspace's folder", f"this folder, {state.folder}", "dir"))
    return out


def found_lines(state: State, repos: list[Repo]) -> list[str]:
    out = [f"found: {state.folder}, {state.kind}"]
    if state.others:
        out.append(f"  entries beside the checkouts: {', '.join(state.others)}")
    out += [f"  {repo.line()}" for repo in repos]
    doctor = state.doctor
    if doctor is not None:
        shown = doctor.shown()
        out += [f"  epc doctor: {line}" for line in shown] or (
            ["  epc doctor: passes"] if doctor.passed else []
        )
    return out


def ask(state: State, repos: list[Repo]) -> list[str]:
    """The lines of plain setup: the state, the repos without a check, the action items,
    then the questions as one block and the default answers where the closing runs --plan;
    nothing to do where the default plan holds no step and setup asks no question."""
    out = found_lines(state, repos)
    found = refusals(state)
    if found:
        line = closing(state, repos, Answers(), ASK)
        assert line
        return out + refusal_lines(found) + [line]
    out += no_check_lines(state, repos) + item_lines(state, repos)
    asked = questions(state, repos)
    line = closing(state, repos, Answers(), ASK, asked)
    if line is None:
        return out + [NOTHING]
    if asked:
        out += ["Questions:"] + [
            f"  {number}. {text}. Default: {default}. Key: {key}"
            for number, (text, default, key) in enumerate(asked, 1)
        ]
    if "--plan" in line:
        out.append(f"Default answers: {defaults(state, repos, Answers()).json()}")
    return out + [line]


def same_repo(url: str, origin: str | None) -> bool:
    if not origin:
        return False
    (host, name), (held, held_name) = provider.provider(url), provider.provider(origin)
    if host is not None and held is not None:
        assert name is not None and held_name is not None
        return host == held and name.lower() == held_name.lower()
    return url == origin


def why_unoffered(repo: Repo) -> str:
    assert repo.skip
    return WHY[repo.skip].format(name=repo.name)


def misfit(what: str, fix: str, mode: str) -> Failure:
    """The refusal of an answer that fits no part of the state.
    The fix: the fix argument in --plan;
    in --apply, `epc setup --plan`, as the live state changed since the plan."""
    return Failure(f"{what}; {fix if mode != APPLY else 'run `epc setup --plan`'}")


def check_answers(state: State, answers: Answers, repos: list[Repo], mode: str) -> None:
    folder, kind, takes = state.folder, state.kind, TAKES[state.kind]
    for key in ("dir", "move"):
        if getattr(answers, key) and key not in takes:
            raise misfit(f"{key}: {folder} is {kind}, which takes no {key}", f"drop {key}", mode)
    moves_of(state, answers, mode)
    named = {repo.name: repo for repo in repos}
    here = [name for name, repo in named.items() if not repo.added]
    for name, url in answers.urls.items():
        if "url" not in takes:
            raise misfit(
                f"repos.{name}.url: {folder} is {kind}, which takes no url", "drop the url", mode
            )
        if name in here and not same_repo(url, named[name].url):
            held = (
                f"'s origin here is {named[name].url}" if named[name].url else " here has no origin"
            )
            raise misfit(f"repos.{name}.url: {name}{held}", "drop the url", mode)
    for name in answers.repos:
        if name not in named:
            raise misfit(
                f"repos.{name}: no repo {name} here",
                f"name one of {', '.join(here) or 'none'}, or give its url",
                mode,
            )
    offered = {repo.name for repo in candidates(repos)}
    for name in answers.adopted:
        repo = named[name]
        if repo.stage == ENDING:
            raise misfit(
                f"repos.{name}.adopt: {name}'s adoption is ending",
                f"set it false, then run `{end_command(name)}`",
                mode,
            )
        if name not in offered and name not in progressed(repos):
            raise misfit(
                f"repos.{name}.adopt: {why_unoffered(repo)}", f"set repos.{name}.adopt false", mode
            )
        if answers.adopting(name) and not repo.local:
            raise misfit(
                f"repos.{name}.adopt: {name} is yet to clone and takes no keys now",
                "adopt it with {}; the agent proposes its check on its PR",
                mode,
            )
    for repo in repos:
        if (
            repo.offered
            and repo.adoption is not None
            and repo.stage != ENDING
            and (answers.repos.get(repo.name, {}).get("adopt") is False)
        ):
            raise misfit(
                f"repos.{repo.name}.adopt is false, yet {repo.name}'s adoption is open: {repo.adoption.url}",
                f"adopt the repo, or on the user's word run `{end_command(repo.name)}`",
                mode,
            )
    for name in answers.adopted if mode == PLAN else ():
        repo, adopt = named[name], answers.adopting(name)
        if adopt and repo.stage == TASK and checked(repo):
            data = config_at(repo, f"refs/heads/{repo.task_branch}")
            check, setup = committed(repo)
            if commands_of(merged(data, adopt)) != commands_of(data):
                held = "; ".join(
                    filter(
                        None,
                        (
                            f"checkout setup {setup}" if setup else None,
                            f"check {check}" if check else "no check",
                        ),
                    )
                )
                raise misfit(
                    f"repos.{name}.adopt: its task branch {repo.task_branch} committed {held} in "
                    f"{layout.CONFIG}, which stands",
                    "adopt it with {}",
                    mode,
                )


def movable(state: State) -> list[str]:
    """The entries a move takes: outside a workspace, those beside the checkouts; in one,
    each root entry outside the workspace's own and the branch folders, dotfiles aside."""
    if state.kind != WORKSPACE:
        return state.others
    assert state.workspace is not None
    root = state.workspace.root.resolve()
    held = {
        found.root.relative_to(root).parts[0]
        for found in layout.checkouts(state.workspace)
        if found.root is not None
    }
    return [
        name
        for name in entries(state.folder)
        if not name.startswith(".") and name not in OWN and name not in held
    ]


def moves_of(
    state: State, answers: Answers, mode: str
) -> tuple[list[tuple[str, Path, Path]], list[str]]:
    """(each move left as (entry, source, place),
    a line for each move left elsewhere) of answers' moves; refuses, in one line,
    a move that fits no part of the state, before any move runs.
    In a built workspace, a move whose entry is gone and whose place exists is done."""
    folder, root = state.folder, workspace_root(state, answers)
    assert root
    built = layout.find_workspace(root) == root.resolve()
    entries_held, out, elsewhere, places = movable(state), [], [], {}
    for entry, target in answers.move.items():
        norm = os.path.normpath(target)
        parts = Path(norm).parts
        source, place = folder / entry, root / norm
        if norm == "." or not parts:
            raise misfit(
                f"move.{entry}: {target} names the workspace's folder",
                "name a path inside the workspace's folder",
                mode,
            )
        if place == source:
            continue
        if built and not (source.exists() or source.is_symlink()):
            if place.exists() or place.is_symlink():
                continue
            if state.kind == WORKSPACE:
                elsewhere.append(f"move.{entry}: {folder} holds no {entry}; skipped")
                continue
        if entry not in entries_held:
            raise misfit(
                f"move.{entry}: {folder} holds no entry {entry} that setup moves",
                f"name one of {', '.join(entries_held) or 'none'}",
                mode,
            )
        if parts[0] in OWN:
            raise misfit(
                f"move.{entry}: {place} lies in the workspace's own", "name a free path", mode
            )
        if root == folder and parts[0] in answers.move:
            raise misfit(
                f"move.{entry}: {place} lies in the moved entry {parts[0]}",
                "name a free path",
                mode,
            )
        if source in place.parents:
            raise misfit(f"move.{entry}: {place} lies in {entry}", "name a free path", mode)
        if place.exists() or place.is_symlink():
            raise misfit(f"move.{entry}: {place} exists", "name a free path", mode)
        blocking = next(
            (
                held
                for held in reversed(list(place.parents)[: len(parts) - 1])
                if (held.exists() or held.is_symlink()) and not held.is_dir()
            ),
            None,
        )
        if blocking is not None:
            raise misfit(f"move.{entry}: {blocking} is no folder", "name a free path", mode)
        for other, held in places.items():
            if held == norm or Path(norm).is_relative_to(held) or Path(held).is_relative_to(norm):
                raise misfit(
                    f"move.{other} and move.{entry} name one path",
                    "name a free path for each",
                    mode,
                )
        places[entry] = norm
        out.append((entry, source, place))
    return out, elsewhere


def defaults(state: State, repos: list[Repo], answers: Answers) -> Answers:
    adopting = default_adopt(repos)
    given = answers.repos
    out = {repo.name: dict(given.get(repo.name, {})) for repo in repos}
    out.update((name, dict(entry)) for name, entry in given.items() if name not in out)
    for name, entry in out.items():
        entry.setdefault("adopt", {} if name in adopting else False)
    return Answers(answers.dir, out, dict(answers.move))


def resolved(state: State, answers: Answers, repos: list[Repo]) -> Answers:
    check_answers(state, answers, repos, PLAN)
    return defaults(state, repos, answers)


def plan_closing(
    state: State,
    repos: list[Repo],
    answers: Answers,
    held: Sequence[Repo] = (),
    pending: bool = True,
    install: bool = False,
) -> list[str]:
    """The lines closing a plan:
    the confirmation and --apply command while steps or the install wait, else the next step."""
    if install:
        return [confirm_line(answers, held, install)]
    line = closing(state, repos, answers, PLAN, held=held)
    if line and line.startswith(CONFIRM):
        return [line]
    if pending or not line:
        return [confirm_line(answers, held)]
    return [line] + ([apply_command(answers)] if line.endswith(PLAN_COMMAND) else [])


def restart(env: dict[str, str] | None, root: Path, folder: Path) -> str:
    """The step after the building, up to the command it runs:
    resuming this conversation in the workspace root
    where the session's folder is root and the agent is known,
    else a fresh session there."""
    resume = resume_step(env, root) if root == folder else None
    if resume is None:
        return f"open a new agent session in {root} and run"
    step, named = resume
    there = "there" if named else f"in {root}"
    return f'{step}, then say "continue setup"; or open a new session {there} and run'


def adoption_steps(state: State, repos: list[Repo], answers: Answers) -> list[str]:
    adopted = [repo for repo in repos if repo.name in answers.adopted]
    adopting = working(repos, answers.adopted)
    built = [repo for repo in adopting if unbuilt(repo, answers)]
    steps = [
        f"open {repo.name}'s adoption issue in {provider.provider(repo.origin)[1]}"
        for repo in adopting
        if repo.adoption is None and repo.stage is None
    ]
    if built:
        steps.append(f"adopt {', '.join(repo.name for repo in built)} on {FEATURE}")
    steps += [f"{repo.name}: {remaining(repo, answers)}" for repo in adopting]
    steps += [f"{repo.name}: {repo.skip}; no step" for repo in adopted if repo.stage == ADOPTED]
    if not adopted:
        steps.append("adopt no repo")
    return steps + [
        SKIPPED.format(name=repo.name, why=repo.skip.removeprefix(UNMANAGED))
        for repo in repos
        if repo.skip and repo.stage not in (ADOPTED, MERGED)
    ]


def plan_lines(
    state: State, answers: Answers, repos: list[Repo], env: dict[str, str] | None
) -> list[str]:
    root = workspace_root(state, answers)
    assert root
    out = found_lines(state, repos)
    out.append("the plan:")
    steps = []
    if state.plan is None:
        steps.append(
            f"{root} becomes the workspace: "
            + shlex.join(["epc", "init", *filter(None, [target_dir(state.folder, answers)])])
        )
    else:
        steps.append(
            f"convert{'' if target_dir(state.folder, answers) else ' in place'}: {state.convert}"
        )
        steps += state.plan.lines(refusals=False)
    found = refusals(state)
    if found:
        line = closing(state, repos, answers, PLAN)
        assert line
        return out + [f"  {step}" for step in steps] + refusal_lines(found) + [line]
    install = install_steps(state, repos, answers)
    steps = install + steps + add_steps(root, repos) + move_steps(state, answers)
    steps.append(f"{restart(env, root, state.folder)} the command below")
    steps += adoption_steps(state, repos, answers)
    return (
        out
        + [f"  {step}" for step in steps]
        + plan_closing(state, repos, answers, install=bool(install))
    )


def install_steps(state: State, repos: list[Repo], answers: Answers) -> list[str]:
    slug, left = uninstalled(state, repos, answers.adopted)
    if not left:
        return []
    assert slug is not None  # an app with repos left out
    return [
        f"first, the user installs the agents' app {slug} on {repo}: {agent.install_page(slug)}"
        for repo in left
    ]


def check_installed(state: State, repos: list[Repo], answers: Answers) -> None:
    slug, left = uninstalled(state, repos, answers.adopted)
    if left:
        assert slug is not None
        raise Failure(f"{agent.not_installed(slug, joined(left))}, then run {AGAIN}")


def uninstalled(
    state: State, repos: list[Repo], names: Collection[str]
) -> tuple[str | None, list[str]]:
    """(the agents' app's slug,
    the owner/repo of each repo of names on GitHub its installation leaves out);
    stops where the app fails or GitHub leaves it or an installation unread."""
    found = [provider.provider(repo.url or "") for repo in repos if repo.name in names]
    on = []
    for host, name in found:
        if host is provider.PROVIDERS[0]:
            assert name is not None
            on.append(name)
    if not on:
        return None, []
    try:
        return agent.uninstalled(state.folder, on)
    except agent.Failure as error:
        if error.status in (200, 401):
            raise Failure(str(error)) from None
        reason = str(error)
    except provider.HostError as error:
        reason = agent.answer(error)
    raise Failure(
        UNREAD.format(reasons=f"the agents' app's installations are unread on GitHub: {reason}")
    )


def move_steps(state: State, answers: Answers) -> list[str]:
    moves, elsewhere = moves_of(state, answers, PLAN)
    return [f"move {source} to {place}" for _, source, place in moves] + elsewhere


def add_steps(root: Path, repos: list[Repo]) -> list[str]:
    return [
        "epc repo add " + shlex.quote(clone_arg(repo.name, repo.url))
        for repo in repos
        if repo.added and repo.url
    ]


def remaining(repo: Repo, answers: Answers) -> str:
    if repo.stage == CLOSED:
        return repo.filled(f"{CLOSED_PR}; the user runs `gh pr reopen {{url}}`, or `{{end}}`")
    if repo.stage in (SQUASHED, OPEN):
        return repo.filled(PROGRESS[repo.stage]) + "; next: the deliver skill"
    steps = {None: ["task worktree", "epc install"], BRANCH: ["epc install"]}.get(repo.stage, [])
    if repo.stage == TASK and checked(repo):
        check, setup = committed(repo)
    else:
        check, setup = adopt_commands(answers.adopting(repo.name))
    return commands_step(steps, setup, check, answers.skips_setup(repo.name))


def commands_step(steps: list[str], setup: str | None, check: str | None, skip: bool) -> str:
    steps = steps + (
        [f"checkout setup `{setup}`" + (" saved unrun" if skip else "")] if setup else []
    )
    steps += [f"check `{check}`"] if check else []
    done = ", ".join(steps) + "; committed" if steps else "task committed"
    return done + ("" if check else "; no check: the agent proposes one on its PR")


def workspace_plan_lines(state: State, answers: Answers, repos: list[Repo]) -> list[str]:
    """Every step --apply takes in the workspace, then the closing line:
    the user's confirmation where nothing of the adoption ran yet; else the next step's command."""
    root = state.folder
    assert state.doctor is not None and state.workspace is not None
    state.doctor.installs = answers.adopted
    out = found_lines(state, repos)
    out.append("the plan:")
    adopting = working(repos, answers.adopted)
    held = blocked(state, adopting)
    install = install_steps(state, repos, answers)
    steps = install + [f"first, the user {delete_item(repo, 'runs')}" for repo in held]
    if state.update:
        steps.append(f"epc update: pin {state.update}, from {state.workspace.version}")
    steps += add_steps(root, repos) + move_steps(state, answers)
    steps += [f"{fix} (doctor's fix)" for fix in state.doctor.fixes()]
    steps += [f"the user's item: {item}" for item in state.doctor.user_items()]
    steps += [f"the agent's item from epc doctor: {item}" for item in state.doctor.items()]
    steps += [f"{repo.name}: {SYNC_STEP}" for repo in repos if repo.stage == MERGED]
    steps += adoption_steps(state, repos, answers)
    pending = bool(
        state.update
        or add_steps(root, repos)
        or moves_of(state, answers, PLAN)[0]
        or state.doctor.fixes()
        or any(repo.stage == MERGED for repo in repos)
        or any(unbuilt(repo, answers) for repo in adopting)
    )
    return (
        out
        + [f"  {step}" for step in steps]
        + plan_closing(state, repos, answers, held, pending, bool(install))
    )


def apply_command(answers: Answers) -> str:
    return f"epc setup --apply <<'EOF'\n{answers.json()}\nEOF"


def end_command(name: str) -> str:
    return f"epc setup --end {name}"


def clone_arg(name: str, url: str) -> str:
    try:
        same = workspace.repo_name(url) == name
    except workspace.Failure:
        same = False
    return url if same else f"{name}={url}"


def epc_argv() -> list[str]:
    """The epc running each step: PATH's,
    which runs the release the workspace pins and the newest outside one, else this tree's."""
    found = shutil.which("epc")
    return (
        [found]
        if found
        else [sys.executable, str(Path(__file__).resolve().parents[2] / launcher.COMMAND)]
    )


def run_step(
    argv: list[str],
    cwd: str | Path,
    rerun: str,
    shown: str | None = None,
    quiet: bool = False,
    refuse: bool = True,
) -> int:
    """Runs a building step in cwd, its output passed through, its command printed unless quiet;
    a failure refuses, naming rerun, unless refuse is false; its exit status."""
    shown = shown or shlex.join(argv)
    if not quiet:
        print(f"run: {shown}", flush=True)
    env = {**config.project_env(), config.IN_SETUP: "1"}
    ran = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL)
    if ran.returncode != 0 and refuse:
        raise step_failure(shown, ran.returncode, rerun)
    return ran.returncode


def step_failure(shown: str, status: int, rerun: str) -> Failure:
    return Failure(f"`{shown}` exited {status}; fix what it names, then run {rerun}")


def run_epc(args: list[str], cwd: str | Path, rerun: str) -> int:
    return run_step([*epc_argv(), *args], cwd, rerun, shlex.join(["epc", *args]))


def install_worktree(held: layout.Workspace, path: Path, rerun: str) -> None:
    """epc install in path, in this process where runs_here is true."""
    try:
        here = runs_here(held, launcher.pinned_tree(held))
    except launcher.Failure:
        here = False
    if not here:
        run_epc(["install"], path, rerun)
        return
    from . import install

    print("run: epc install", flush=True)
    status = called("install", lambda: install.install(path, in_setup=True))
    sys.stdout.flush()
    if status:
        raise step_failure("epc install", status, rerun)


def build(state: State, answers: Answers, rerun: str) -> int:
    folder, target = state.folder, target_dir(state.folder, answers)
    if state.plan is None:
        return run_epc(["init", *filter(None, [target])], folder, rerun)
    if target is not None:
        return run_epc(shlex.split(state.convert)[1:], folder, rerun)
    os.chdir(state.home.parent)  # setup's own folder moves with the checkout
    return run_epc(["convert", "--worktrees"], state.home, rerun)


def add_and_move(
    root: Path, answers: Answers, moves: list[tuple[str, Path, Path]], rerun: str
) -> None:
    held = layout.read_workspace(root).repos
    for name, url in answers.urls.items():
        if name not in held:
            run_epc(["repo", "add", clone_arg(name, url)], root, rerun)
    for _, source, place in moves:
        place.parent.mkdir(parents=True, exist_ok=True)
        source.rename(place)
        print(f"moved {source} to {place}", flush=True)


def apply(state: State, given: Answers, repos: list[Repo], env: dict[str, str] | None) -> list[str]:
    folder, root = state.folder, workspace_root(state, given)
    assert root
    built = built_root(state, given)
    if built is not None:
        add_and_move(built, given, moves_of(state, given, APPLY)[0], AGAIN)
        return [f"found: {built}, {WORKSPACE}", resume_line(env, built, folder, given)]
    check_answers(state, given, repos, APPLY)
    check_installed(state, repos, given)
    found = refusals(state)
    if found:
        line = closing(state, repos, given, APPLY)
        assert line
        return found_lines(state, repos) + refusal_lines(found) + [line]
    moves = moves_of(state, given, APPLY)[0]
    build(state, given, AGAIN)
    add_and_move(root, given, moves, AGAIN)
    return [f"built the workspace {root}", resume_line(env, root, folder, given)]


def resume_line(env: dict[str, str] | None, root: Path, folder: Path, answers: Answers) -> str:
    return f"Next, {restart(env, root, folder)}:\n{apply_command(answers)}"


def apply_workspace(
    held: Path, state: State, repos: list[Repo], given: Answers, host: Host
) -> list[str]:
    """The lines of --apply in the workspace held, read as state and repos, url repos included:
    epc repo add per url, the moves; then epc update,
    doctor's fixes and each adopted repo's steps up to its task's commit; then the action items.
    Each re-read stops where stop_at_issues does."""
    answers = replace(given, dir=None)
    check_answers(state, answers, repos, APPLY)
    check_installed(state, repos, answers)
    moves, elsewhere = moves_of(state, answers, APPLY)
    add_and_move(state.folder, answers, moves, AGAIN)
    answers = replace(answers, move={})
    if answers.urls or moves:
        state, repos = reread(held, host)
    check_answers(state, answers, repos, APPLY)
    deleting = blocked(state, [repo for repo in repos if repo.name in answers.adopted])
    if deleting:
        line = closing(state, repos, answers, APPLY, held=deleting)
        assert line
        return found_lines(state, repos) + [
            *[
                STALE_BRANCH.format(
                    name=repo.name,
                    before="opening its adoption issue"
                    if repo.adoption is None
                    else "its first step",
                )
                for repo in deleting
            ],
            "action items:",
            *[f"  the user: {delete_item(repo)}" for repo in deleting],
            line,
        ]
    if state.update:
        run_epc(["update"], state.folder, AGAIN)
        state, repos = reread(held, host)
    assert state.doctor is not None
    fixes = state.doctor.fixes()
    for fix in fixes:
        run_epc(shlex.split(fix)[1:], state.folder, AGAIN)
    if fixes:
        state, repos = reread(held, host)
    if building(repos, answers.adopted):
        try:
            adopt(state, repos, answers, host, AGAIN)
        except Stopped as stop:
            return [str(stop)]
        state, repos = reread(held, host)
    if any(repo.stage == MERGED for repo in repos):
        run_epc(["sync"], state.folder, AGAIN)
        state, repos = reread(held, host)
    out = found_lines(state, repos) + elsewhere
    out += no_check_lines(state, repos) + item_lines(state, repos)
    return out + [closing(state, repos, answers, APPLY) or NOTHING]


def no_check_item(name: str) -> str:
    return NO_CHECK_ITEM.format(name=name)


def no_check_lines(state: State, repos: list[Repo]) -> list[str]:
    """The no-check item of each adoption repo whose task, committed or squashed, holds no check:
    the agent raises it once the repo's draft PR opens."""
    out = []
    for repo in repos:
        if repo.adoption is None or not repo.local or repo.stage not in (TASK, SQUASHED):
            continue
        ref = f"refs/heads/{repo.task_branch if repo.stage == TASK else FEATURE}"
        if "check" not in config_at(repo, ref):
            out.append(
                f"{repo.name}: no check; on its draft PR, raise the item {NO_CHECK_NAME}: "
                f"{no_check_item(repo.name)}"
            )
    return out


def adoption_body(text: str, number: int, name: str) -> str:
    """text, the body of name's adoption issue number,
    holding the Planned line of its adoption task <name>#<number>.1 where it lacks one."""
    if adoption_task(text)[0] is not None:
        return text
    return tracking.put(text, f"{name}#{number}.1", tracking.PLANNED, "Planned", title=TASK_TITLE)


def open_adoption(repos: list[Repo], session: provider.Session) -> None:
    """Gives each of repos its open adoption issue: the issue opened in the repo where none is open,
    of the Feature issue type where the host offers it, holding its adoption task's line."""
    for repo in repos:
        issue = repo.adoption.issue if repo.adoption is not None else None
        if issue is None:
            name = provider.provider(repo.origin)[1]
            assert name is not None
            skeleton = f"## {body.NEEDS_ATTENTION}\n\n{body.EMPTY_NEEDS}\n\n## {tracking.TASKS}\n\n{body.EMPTY_LIST}\n"
            with writing(f"the adoption issue of {name}", f"turn on Issues in {name}'s settings"):
                issue = session.create_issue(name, ISSUE_TITLE, skeleton, ISSUE_TYPE)
            print(f"opened {repo.name}'s adoption issue {web_url(issue)}", flush=True)
        with writing(f"the adoption task's line of {web_url(issue)}"):
            session.edit_body(
                issue.repo, issue.number, lambda text: adoption_body(text, issue.number, repo.name)
            )
        repo.adoption = Adoption.of(session.details(issue.repo, issue.number))
        repo.task = repo.adoption.task
        if repo.task is None:
            raise Failure(
                UNTITLED.format(
                    name=repo.name,
                    url=repo.adoption.url,
                    title=TASK_TITLE,
                    number=issue.number,
                    again=AGAIN,
                )
            )


def holds(repo: Repo, ref: str) -> bool:
    assert repo.primary is not None
    return (
        workspace.read_git("cat-file", "-e", f"{ref}:{layout.CONFIG}", cwd=repo.primary) is not None
    )


def config_at(repo: Repo, ref: str) -> dict[str, Any]:
    assert repo.primary is not None
    text = workspace.read_git("show", f"{ref}:{layout.CONFIG}", cwd=repo.primary)
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def committed(repo: Repo) -> tuple[str | None, str | None]:
    """(check, checkout setup) of the epicycle.json on repo's task branch, as adopt_commands names
    the check;
    None for each it lacks."""
    data = config_at(repo, f"refs/heads/{repo.task_branch}")
    check, checkout = data.get("check"), data.get("checkout")
    if isinstance(check, dict):
        check = check.get("feature") or check.get("commit") or check.get("pr")
    setup = checkout.get("setup") if isinstance(checkout, dict) else None
    return (check if isinstance(check, str) else None), (setup if isinstance(setup, str) else None)


def checked(repo: Repo) -> bool:
    """Whether repo's check step is done: its task branch's epicycle.json holds a check,
    or a commit to it after the install's."""
    assert repo.primary is not None
    branch = f"refs/heads/{repo.task_branch}"
    if "check" in config_at(repo, branch):
        return True
    commits = workspace.read_git(
        "rev-list", f"refs/heads/{FEATURE}..{branch}", "--", layout.CONFIG, cwd=repo.primary
    )
    return len((commits or "").split()) > 1


def run_shell(command: str, cwd: Path) -> int:
    print(f"run: {command}  (in {cwd})", flush=True)
    return subprocess.run(
        command, shell=True, cwd=cwd, env=config.project_env(), stdin=subprocess.DEVNULL
    ).returncode


def merged(data: dict[str, Any], adopt: dict[str, Any]) -> dict[str, Any]:
    """data, a parsed epicycle.json, with the adopt object merged in, each object a key deep."""
    out = dict(data)
    for key, value in adopt.items():
        held = out.get(key)
        out[key] = (
            {**held, **value} if isinstance(held, dict) and isinstance(value, dict) else value
        )
    return out


def set_check(repo: Repo, answers: Answers, rerun: str) -> None:
    """Merges repo's adopt object into the epicycle.json of its task worktree,
    runs the checkout setup there, unless skipped, and the check.feature the object names,
    then commits the file; a failure restores the file and stops."""
    adopt = answers.adopting(repo.name)
    if not adopt or checked(repo):
        return
    path = repo.task_worktree
    data = merged(json.loads((path / layout.CONFIG).read_text(encoding="utf-8")), adopt)
    (path / layout.CONFIG).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _, setup = adopt_commands(data)
    setup = None if answers.skips_setup(repo.name) else setup
    code = run_shell(setup, path) if setup else 0
    if code:
        workspace.git("checkout", "HEAD", "--", layout.CONFIG, cwd=path)
        raise Stopped(SETUP_FAILED.format(name=repo.name, command=setup, code=code))
    if config.Config(adopt).check_feature and run_step(
        [*epc_argv(), "check"], path, rerun, "epc check", refuse=False
    ):
        workspace.git("checkout", "HEAD", "--", layout.CONFIG, cwd=path)
        raise Stopped(CHECK_FAILED.format(name=repo.name, path=path, again=AGAIN))
    if commit(path, CHECKED, rerun, layout.CONFIG, refuse=False):
        workspace.git("checkout", "HEAD", "--", layout.CONFIG, cwd=path)
        raise Stopped(HOOK_FAILED.format(name=repo.name, path=path, again=AGAIN))


def commit(path: Path, message: str, rerun: str, *paths: str, refuse: bool = True) -> int:
    run_step(["git", "add", *(["--", *paths] if paths else ["-A"])], path, rerun, quiet=True)
    code = run_step(["git", "commit", "-q", "-m", message], path, rerun, quiet=True, refuse=refuse)
    if not code:
        print(f"committed: {message}", flush=True)
    return code


def adopt(state: State, repos: list[Repo], answers: Answers, host: Host, rerun: str) -> None:
    """Runs the adoption's steps for each repo answers adopt,
    each step for every repo before the next: the issue, the feature worktrees, the task worktrees,
    the install and its commit, the checkout setup and the check, committed."""
    built = building(repos, answers.adopted)
    assert host.session is not None and state.workspace is not None
    open_adoption(built, host.session)
    ws, root = state.workspace, state.folder
    missing = [repo.name for repo in built if not worktree.on_branch(ws, repo.name, FEATURE)]
    if missing:
        run_epc(["worktree", "add", FEATURE, "--repo", ",".join(missing)], root, rerun)
    for repo in built:
        if not (repo.task_worktree / ".git").exists():
            assert repo.task
            run_epc(["task", "start", repo.task, FEATURE], root, rerun)
    for repo in built:
        if not holds(repo, f"refs/heads/{repo.task_branch}"):
            path = repo.task_worktree
            install_worktree(ws, path, rerun)
            commit(path, INSTALLED, rerun)
    for repo in built:
        set_check(repo, answers, rerun)


def working(repos: list[Repo], names: Collection[str]) -> list[Repo]:
    return [repo for repo in repos if repo.name in names and repo.stage not in (MERGED, ADOPTED)]


def unbuilt(repo: Repo, answers: Answers) -> bool:
    """Whether setup's steps remain for repo: before its install's commit,
    or an adopt object its task branch lacks."""
    if repo.stage in (None, BRANCH):
        return True
    return repo.stage == TASK and bool(answers.adopting(repo.name)) and not checked(repo)


def building(repos: list[Repo], names: Collection[str]) -> list[Repo]:
    return [repo for repo in repos if repo.name in names and repo.stage in (None, BRANCH, TASK)]


def remote_branch(repo: Repo) -> bool:
    if repo.remote is None:
        repo.remote = bool(
            repo.local
            and repo.primary
            and workspace.read_git(
                "ls-remote",
                "--heads",
                "origin",
                f"refs/heads/{FEATURE}",
                cwd=repo.primary,
            )
        )
    return repo.remote


def owned(repo: Repo, pull: provider.Details) -> bool:
    """Whether pull belongs to repo's adoption: its head commit is on the local feature branch,
    else, where none is, on origin's; --end deletes both refs."""
    assert repo.primary is not None
    if not (repo.local and pull.sha):
        return False
    ref = f"refs/heads/{FEATURE}"
    if not worktree.has_ref(repo.primary, ref):
        ref = f"refs/remotes/origin/{FEATURE}"
    return (
        workspace.read_git("merge-base", "--is-ancestor", pull.sha, ref, cwd=repo.primary)
        is not None
    )


def blocked(state: State, repos: list[Repo]) -> list[Repo]:
    """The repos before their task branch whose origin holds the adoption's feature branch,
    which no open adoption owns: the user deletes it before the adoption starts there."""
    return [repo for repo in repos if repo.stage is None and remote_branch(repo)]


def delete_item(repo: Repo, verb: str = "run") -> str:
    return f"{verb} `git -C {shlex.quote(str(repo.primary))} push --no-verify origin --delete {FEATURE}`"


def item_lines(state: State, repos: list[Repo]) -> list[str]:
    """The action items in a workspace: the user's (a closed PR's reopening,
    settings to apply or wanting admin access to read, secrets to move),
    then the agent's (doctor's lines no step covers)."""
    if state.doctor is None:
        return []
    user = [repo.filled(REOPEN_ITEM) for repo in repos if repo.stage == CLOSED]
    user += state.doctor.user_items()
    agent = [f"from epc doctor: {item}" for item in state.doctor.items()]
    if not (user or agent):
        return []
    return (
        ["action items:"]
        + [f"  the user: {item}" for item in user]
        + [f"  the agent: {item}" for item in agent]
    )


def deletion(held: Sequence[Repo]) -> str:
    return (
        f"the user deletes the remote branch {FEATURE} of {', '.join(repo.name for repo in held)}"
    )


def confirm_line(answers: Answers, held: Sequence[Repo] = (), install: bool = False) -> str:
    then = "they install the agents' app and confirm" if install else "they confirm"
    then += f" and {deletion(held)}" if held else ""
    return f"{CONFIRM} {then}, run:\n{apply_command(answers)}"


def closing(
    state: State,
    repos: list[Repo],
    answers: Answers,
    mode: str,
    asked: Sequence[tuple[str, str, str]] = (),
    held: Sequence[Repo] = (),
) -> str | None:
    """The line closing the output of mode, ASK, PLAN or APPLY, read from the live state:
    a refusal's fix; the questions asked;
    the rerun once the user deletes the remote branch of the repos held;
    the user's confirmation of a plan starting an adoption; the rerun of an adoption's --end;
    the deliver skill's step once each adoption repo is past setup's part;
    else the next step's command, None for a settled workspace with nothing left.
    A plan's command holds its JSON."""
    command = {ASK: ASK_COMMAND, PLAN: PLAN_COMMAND}.get(mode, AGAIN)
    outside = state.kind != WORKSPACE
    if outside and refusals(state):
        return {
            ASK: "Fix each refusal, then run `epc setup` again.",
            PLAN: "Fix each refusal, then run `epc setup --plan` again.",
            APPLY: f"Fix each refusal, then run {command}",
        }[mode]
    if asked:
        return ASK_LINE
    if held:
        if mode == PLAN and starts(repos, answers):
            return confirm_line(answers, held)
        return f"Next, once {deletion(held)}, run {command}"
    if outside or (mode == PLAN and starts(repos, answers)):
        return confirm_line(answers)
    assert state.doctor is not None
    ending = [repo.name for repo in repos if repo.stage == ENDING]
    if ending:
        return f"Next, run {' and '.join(f'`{end_command(name)}`' for name in ending)} again"
    left = [
        repo for repo in repos if repo.adoption is not None and repo.stage not in (MERGED, ADOPTED)
    ]
    if (
        any(repo.stage in DELIVERS for repo in left)
        and not any(unbuilt(repo, answers) for repo in left)
        and not any(repo.stage == MERGED for repo in repos)
    ):
        return f"Next, {REVIEW_DELIVER if any(repo.stage == TASK for repo in left) else DELIVER}"
    closed = [repo.name for repo in repos if repo.stage == CLOSED]
    if closed:
        return f"Next, once {reopen_waits(closed)}, run {command}"
    if state.doctor.items():
        return f"Next, act on the agent's items, then run {command}"
    if state.doctor.user_items():
        return f"Next, once the user acts on their items, run {command}"
    if settled(state, repos):
        return None
    return f"Next, run {command}"


def starts(repos: list[Repo], answers: Answers) -> bool:
    return not any(repo.adoption and repo.stage != ADOPTED for repo in repos) or any(
        repo.name in answers.adopted and repo.adoption is None and repo.stage is None
        for repo in repos
    )


def reopen_waits(names: list[str]) -> str:
    if len(names) == 1:
        return f"the user reopens {names[0]}'s PR or asks to end {names[0]}'s adoption"
    owners = " and ".join(f"{name}'s" for name in names)
    return f"the user reopens or asks to end each of {owners} adoption PRs"


def settled(state: State, repos: list[Repo]) -> bool:
    """Whether the workspace leaves setup nothing: no adoption open, no pin update,
    no fix or item of doctor's, no merged repo waiting for epc sync, set-up ones aside."""
    return (
        state.kind == WORKSPACE
        and state.update is None
        and state.doctor is not None
        and not state.doctor.pending
        and not any(
            repo.adoption and repo.stage != ADOPTED or repo.stage == MERGED for repo in repos
        )
    )


def ended_body(text: str, name: str) -> str:
    """text, an adoption issue's body, the line of each task whose id names name struck as ENDED,
    a cancelled task's aside."""
    lines, newline = body.lines_of(text)
    for task, (index, title, rank) in tracking.task_lines(lines).items():
        if tracking.of_repo(task, name) and rank != tracking.CANCELLED:
            lines[index] = tracking.render(task, title, tracking.CANCELLED, ENDED)
    return newline.join(lines)


def ended_fixes(text: str, name: str, adopted: str | None) -> list[str]:
    """The fix tasks of name in text, an adoption issue's body, that ended_body ends:
    each task whose id names name besides adopted, the adoption's task, a cancelled task's aside."""
    return [
        task
        for task, (_, _, rank) in tracking.task_lines(body.lines_of(text)[0]).items()
        if tracking.of_repo(task, name) and task != adopted and rank != tracking.CANCELLED
    ]


def end_adoption(state: State, repos: list[Repo], host: Host, name: str) -> list[str]:
    """Ends name's adoption: its open PR closes, the line of each task whose id names it is struck,
    worktree.end removes its task and feature worktrees, their peers and its local branches,
    then its adoption issue closes as not planned.
    Returns the output lines: the ending, the issue's close,
    the user's item deleting its remote branch and the closing line."""
    repo = next((repo for repo in repos if repo.name == name), None)
    if repo is None:
        raise Failure(f"--end {name}: the workspace holds no repo {name}; drop --end")
    if repo.stage in (MERGED, ADOPTED):
        raise Failure(f"--end {name}: {name}'s adoption PR merged; nothing to end")
    adoption = repo.adoption
    if adoption is None:
        raise Failure(f"--end {name}: {name} holds no open adoption issue; drop --end")
    issue, session = adoption.issue, host.session
    assert session is not None and state.workspace is not None
    rerun = end_command(name)
    try:
        folders = worktree.ending(state.workspace, name, FEATURE, rerun) if repo.local else []
    except worktree.Failure as error:
        raise Failure(str(error)) from None
    pull = repo.pull
    if pull is not None and pull.state in ("open", "draft"):
        with writing(f"the closing of {name}'s PR {web_url(pull)}"):
            session.close_pull(pull.repo, pull.number)
        print(f"closed {name}'s PR {web_url(pull)}", flush=True)
    fixes = []

    def ended(text: str) -> str:
        fixes[:] = ended_fixes(text, name, adoption.task)
        return ended_body(text, name)

    with writing(f"the striking of {name}'s task line on {web_url(issue)}"):
        wrote = session.edit_body(issue.repo, issue.number, ended)
    if wrote:
        lines = f"{name}'s task line" + (
            f" and that of its fix task {fixes[0]}"
            if len(fixes) == 1
            else f" and those of its fix tasks {', '.join(fixes)}"
            if fixes
            else ""
        )
        print(f"struck {lines} on {web_url(issue)}: {ENDED}", flush=True)
    failed = worktree.end(state.workspace, name, FEATURE, folders, rerun) if repo.local else []
    if failed:
        raise Failure("; ".join(failed))
    if (
        repo.local
        and repo.primary
        and worktree.has_ref(repo.primary, f"refs/remotes/origin/{FEATURE}")
    ):
        run_step(
            ["git", "branch", "-q", "-d", "-r", f"origin/{FEATURE}"],
            repo.primary,
            f"`{rerun}` again",
            quiet=True,
        )
    with writing(f"the closing of {name}'s adoption issue {adoption.url} as {NOT_PLANNED}"):
        session.close_issue(issue.repo, issue.number, NOT_PLANNED.replace(" ", "_"))
    out = [
        f"ended {name}'s adoption; {name} stays unmanaged",
        f"closed {name}'s adoption issue {adoption.url} as {NOT_PLANNED}",
    ]
    if remote_branch(repo):
        out += ["action items:", f"  the user: {delete_item(repo)}"]
    return out + ["Next, run `epc setup`"]


def main(
    args: argparse.Namespace, cwd: str | Path | None = None, env: dict[str, str] | None = None
) -> int:
    cwd = Path(cwd or Path.cwd()).resolve()
    host = Host()
    missing = prerequisite_lines(host, cwd)
    if missing and (args.apply or args.end):
        raise Failure(missing[0])
    if missing:
        rerun = "`epc setup --plan` with the same answers" if args.plan else "`epc setup`"
        print("\n".join(missing + [f"Then run {rerun}."]))
        return 0
    answers = read_answers("plan" if args.plan else "apply") if args.plan or args.apply else None
    held = layout.find_workspace(cwd)
    if held is not None:
        try:
            state, repos = examine_workspace(held, host)
            repos += url_repos({repo.name for repo in repos}, answers or Answers(), host)
            stop_at_issues(state, repos)
            if args.end:
                lines = end_adoption(state, repos, host, args.end)
            elif args.apply:
                lines = apply_workspace(held, state, repos, answers or Answers(), host)
            elif args.plan:
                lines = workspace_plan_lines(
                    state, resolved(state, answers or Answers(), repos), repos
                )
            else:
                lines = ask(state, repos)
        except (Refused, provider.HostError) as error:
            if not (args.end or args.apply):
                raise
            raise Failure(
                refused_line(error, f"`{end_command(args.end)}` again" if args.end else AGAIN)
            ) from None
        except layout.LayoutError as error:
            raise Failure(str(error)) from None
        print("\n".join(lines))
        return 0
    if args.end:
        raise Failure("--end goes with an adoption, in a workspace; run `epc setup` there")
    state = examine(cwd, answers or Answers())
    if state.kind == LINKED:
        print(f"found: {cwd}, {LINKED}")
        print(f"Run `cd {shlex.quote(str(state.primary))} && epc setup`")
        return 0
    repos = read_repos(state, answers or Answers(), host)
    stop_at_issues(state, repos)
    if args.apply:
        lines = apply(state, answers or Answers(), repos, env)
    else:
        lines = (
            plan_lines(state, resolved(state, answers or Answers(), repos), repos, env)
            if args.plan
            else ask(state, repos)
        )
    print("\n".join(lines))
    return 0
