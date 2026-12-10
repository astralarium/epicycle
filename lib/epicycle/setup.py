"""`epc setup`: set up the current folder as an epicycle workspace and adopt the workflow in its repos.

Plain setup prints the folder's state, each repo with its status, then one block of questions, each
with its default and its JSON key, then the default answers. It writes nothing.

--plan reads the answers as JSON on stdin, fills each default and prints every step --apply takes,
closing with the --apply command. It writes nothing and refuses, in one line, an answer that fits
no part of the state. The answers:
  dir                     the workspace's folder; default: the current folder
  move.<entry>            the entry's path in the workspace; default: it stays
  repos.<name>.url        the repo to clone; default: none
  repos.<name>.adopt      false: the repo stays unmanaged; an object: its keys go in the
                          adoption's epicycle.json; default: {} where the repo can adopt
  repos.<name>.skip_setup true: commit checkout.setup unrun

--apply runs each step still missing, so a rerun resumes. Outside a workspace: epc init or epc
convert --worktrees, epc repo add per URL, the moves, then the step restarting the agent session in
the workspace. In one: epc repo add, the moves, epc update, doctor's fixes, then the adoption: its
issue, and per repo a task worktree on chore/epicycle holding epc install's files and its check,
each committed. Setup ends there; the deliver skill reviews and lands each task. A failing checkout
setup or check commit stops in one line. After a merge: epc sync. It closes with the action items
and the next step.

Each mode first checks Python 3.9 or later and gh, on PATH and logged in: plain setup and --plan
list what is missing and stop; --apply and --end refuse, naming the first.

--end <repo> ends that repo's adoption: closes its PR, marks its lines Ended, removes its worktrees
and local branches. It refuses a repo whose PR merged.

--apply and --end close the adoption issue once each repo it holds is ended or adopted and synced,
and its Needs attention holds no unchecked item: completed where one merged, else not planned.

Usage: epc setup [--plan | --apply | --end <repo>], the answers as JSON on stdin

Environment: those of epicycle.provider and epicycle.launcher; PATH (gh and epc); CLAUDECODE,
CLAUDE_CODE_ENTRYPOINT, CODEX_SESSION_ID and CODEX_THREAD_ID (the agent session, whose restart step
the building's closing names).
"""

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import body, config, launcher, layout, provider, tracking, workspace, worktree

# The feature adopting the repos.
FEATURE = "chore/epicycle"
GH_INSTALL = "https://cli.github.com"
# The oldest Python the kit runs on.
PYTHON_FLOOR = (3, 9)

# The States outside a workspace.
EMPTY = "a folder with no entry"
FILES = "a folder of files and no checkout"
CHECKOUTS = "a folder of checkouts"
CLONE = "a lone clone"
BARE = "a bare repo"
LINKED = "a linked worktree outside a workspace"
# The State in a workspace.
WORKSPACE = "a workspace"

# The answers each State takes: dir, move, a repo's url, its adopt.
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
OWN = (layout.PRIMARY, layout.TASKS, layout.VERSIONS, layout.CONFIG, "AGENTS.md", "CLAUDE.md", ".claude", ".codex",
       ".agents", ".ignore", ".gitignore", ".vscode")

# The keys of the answers' JSON, and of each repo's entry in its repos.
ANSWER_KEYS = ("dir", "move", "repos")
REPO_KEYS = ("url", "adopt", "skip_setup")
# The opening of a plan's closing confirmation.
CONFIRM = "Show the user this plan; once"
# The command rerunning --apply, in a line naming no JSON.
AGAIN = "epc setup --apply with the same JSON on stdin"
# The command a plan's closing names, printed below it.
PLAN_COMMAND = "the epc setup --apply command below"

# The adoption feature's issue.
ISSUE_TITLE = f"`{FEATURE}`: adopt the epicycle workflow"
REPOS_LINE = re.compile(r"\s*[-*+]\s+Repos:\s*(.*)")
TASK_LINE = re.compile(r"\s*[-*+]\s+\[[ xX]\]\s+(\S+)\s+Adopt\s+(\S+?):\s*(.*)")
ENDED = "Ended"
# The issue type of the adoption issue, where the host offers it.
ISSUE_TYPE = "Feature"
# The commit of the install's files; the commit of the check.
INSTALLED = "chore: adopt the epicycle workflow"
CHECKED = "chore: set the repo's check"
# The stops at a failing checkout setup and a failing check commit in a task worktree.
SETUP_FAILED = '{name}\'s checkout setup failed: `{command}` exited {code}. Fix the error or continue with "skip_setup": true'
HOOK_FAILED = ("{name}: the commit's hook failed (the check or a block); its output is above. Fix it in the task "
               "worktree {path} and commit, then rerun {again}; or drop check from repos.{name}.adopt")
# The stop of a repo whose origin holds the feature branch of an earlier adoption.
STALE_BRANCH = f"{{name}}: origin holds {FEATURE} from an earlier adoption; stopped before {{before}}"
# The item the agent raises on the draft PR of a repo whose task holds no check.
NO_CHECK_ITEM = "Propose {name}'s check.commit, used to verify each commit"

# A repo's progress in the adoption, in a workspace; None before its task branch.
BRANCH = "branch"  # its task branch, before the install's commit
TASK = "task"  # its task branch holding the install's commit, before the landing
LANDED = "landed"  # its feature branch holding epicycle.json, before its PR
OPEN = "open"  # its PR, open
CLOSED = "closed"  # its PR, closed unmerged
MERGED = "merged"  # its default branch holds epicycle.json on the host; its primary lacks it
ADOPTED = "adopted"  # its primary checkout holds epicycle.json
# The stages past setup's part, which the deliver skill takes on.
DELIVERS = (TASK, LANDED, OPEN)

# A repo's status, beside its place in the adoption: the workflow set up, adoptable, or unmanaged and why.
SET_UP = "epicycle workflow set up"
NOT_SET_UP = "epicycle workflow not set up"
UNMANAGED = "unmanaged: "
FORK = f"{UNMANAGED}a fork"
NO_WRITE = f"{UNMANAGED}no write access"
OFF_GITHUB = f"{UNMANAGED}origin off GitHub"
NOT_FOUND = f"{UNMANAGED}not found on GitHub"
NO_ORIGIN = "no origin"
# The plan's line of a repo that takes no step, for its reason.
SKIPPED = "{name}: {why}; skipped"
# What plain setup prints of a workspace whose default plan holds no step and asks no question.
NOTHING = "nothing to do"


# A closed PR's text; the user's item reopening it.
CLOSED_PR = "PR {url} closed unmerged"
REOPEN_ITEM = "reopen {name}'s PR {url}: gh pr reopen {url}, or tell the agent to end {name}'s adoption"

# A repo's progress at each stage of the adoption, as plain setup names it, each text as Repo.filled takes it.
PROGRESS = {
    BRANCH: "task branch {branch}, epc install pending",
    TASK: "task branch {branch}",
    LANDED: f"task landed on {FEATURE}, PR pending",
    OPEN: "PR {url} open",
    CLOSED: CLOSED_PR,
    MERGED: "merged, waiting for epc sync",
}
# Why a repo of each status takes no adoption, as a refusal names it.
WHY = {FORK: "{name} is a fork", NO_WRITE: "the gh login holds no write access to {name}",
       OFF_GITHUB: "{name}'s origin is off GitHub", NOT_FOUND: "{name} is not found on GitHub",
       NO_ORIGIN: "{name} has no origin", SET_UP: "{name} has the epicycle workflow set up",
       PROGRESS[MERGED]: "{name}: " + PROGRESS[MERGED]}
# The plan's step of a repo at MERGED.
SYNC_STEP = "merged; epc sync"

# The deliver skill's step on the adoption feature, which the closing names once setup's part is done: while
# an adoption task waits to land, from its review.
DELIVER = f"run the deliver skill on {FEATURE}; after the merges, run epc setup"
REVIEW_DELIVER = (f"run the deliver skill on {FEATURE} from the review of each adoption task; after the merges, run "
                  "epc setup")

# setup's modes: plain, --plan, --apply, --end.
ASK, PLAN, APPLY, END = "ask", "plan", "apply", "end"
# Plain setup's closing: with questions; the command each of its other closings runs.
ASK_LINE = "Ask the user all of them in one message, then run epc setup --plan with the answers as JSON on stdin."
ASK_COMMAND = "epc setup --plan with the default answers as JSON on stdin"

# The text setup reads of the lines of bin/epc's doctor, each beside the line it stands for.
DOCTOR = {
    "prefix": re.compile(r"epc doctor: "),  # report: each notice, problem and the result
    "failed": re.compile(r"[0-9]+ failed"),  # report: the count of problems
    "ok": re.compile(r" ok$"),  # report: the result where none failed
    "sync": re.compile(r"epc sync"),  # unused_versions, moved_worktrees: epc sync deletes or repairs it
    "install": re.compile(r"epc install at the workspace root"),  # workspace_pin_problems, the stale harness
    "differs": re.compile(r"Settings >"),  # settings_lines: a setting differing from the kit's, its place
    "unread": re.compile(r"settings (are )?unread"),  # repo_settings, unread_lines: settings left unread
    "admin": re.compile(r"admin access reads them"),  # unread_lines: settings unread for want of admin access
    "no check": re.compile(r"holds no check"),  # config.no_check: a repo without check.commit
}
# (command, the doctor line it fixes): the fixes --apply runs at the root.
FIXES = (("epc sync", DOCTOR["sync"]), ("epc install", DOCTOR["install"]))

# (agent, front end) -> (the step resuming this conversation in the workspace folder {ws}, whether it names {ws}).
RESUMES = {
    ("claude", "cli"): ("exit and run `claude --continue` in {ws}", True),
    ("claude", "vscode"): ("reload the window and reopen this conversation from the Claude Code panel's Session history",
                           False),
    ("claude", "desktop"): ("reopen this conversation in the Code tab", False),
    ("codex", None): ("exit and run `codex resume --last` in {ws}", True),
}


class Failure(Exception):
    """A refusal with its reason; the command exits 1."""


class Stopped(Exception):
    """A stop of --apply at a failing step, its one line; the command exits 0."""


class Refused(Exception):
    """A host write the host refused."""

    def __init__(self, what, error, gone=None):
        super().__init__(what)
        self.what = what  # what went unwritten
        self.error = error  # the HostError
        self.gone = gone  # the fix of a 410


@contextlib.contextmanager
def writing(what, gone=None):
    """Turns a HostError of the host write inside into Refused."""
    try:
        yield
    except provider.HostError as error:
        raise Refused(what, error, gone) from None


def refused_line(error, rerun):
    """The one line of a Refused or a HostError: what went unwritten, a 410's fix, the rerun."""
    if not isinstance(error, Refused):
        return f"{error}; run {rerun}"
    fix = f"{error.gone}, then " if error.gone and error.error.status == 410 else ""
    return f"{error.what} went unwritten: {error.error}; {fix}run {rerun}"


def front_end(env):
    """(agent, front end) of the session running setup, read from its environment: ("claude", cli,
    vscode or desktop), ("codex", None), else (None, None)."""
    if env.get("CLAUDECODE") == "1":
        entry = env.get("CLAUDE_CODE_ENTRYPOINT", "")
        return "claude", {"claude-vscode": "vscode", "claude-desktop": "desktop"}.get(entry, "cli")
    if env.get("CODEX_SESSION_ID") or env.get("CODEX_THREAD_ID"):
        return "codex", None
    return None, None


def resume_step(env, ws):
    """(the step resuming this conversation in the workspace folder ws, whether it names ws); None for
    an unknown agent."""
    found = RESUMES.get(front_end(env))
    return found and (found[0].format(ws=ws), found[1])


@dataclass
class Answers:
    """The user's answers, the JSON object on stdin."""

    dir: str = None  # the workspace's folder; None where the JSON names none
    repos: dict = field(default_factory=dict)  # name -> {"url", "adopt": false | <part of epicycle.json>, "skip_setup"}
    move: dict = field(default_factory=dict)  # entry beside the checkouts -> its path in the workspace

    @property
    def adopted(self):
        """The repos adopted: those whose adopt is an object."""
        return [name for name, entry in self.repos.items() if isinstance(entry.get("adopt"), dict)]

    def adopting(self, name):
        """name's adopt object; {} where it adopts none."""
        held = self.repos.get(name, {}).get("adopt")
        return held if isinstance(held, dict) else {}

    def skips_setup(self, name):
        """Whether name's checkout setup is committed unrun."""
        return self.repos.get(name, {}).get("skip_setup") is True

    @property
    def urls(self):
        """name -> url of each repo given one."""
        return {name: entry["url"] for name, entry in self.repos.items() if entry.get("url")}

    def data(self):
        """The answers as their JSON object."""
        return {**({} if self.dir is None else {"dir": self.dir}), **({"move": self.move} if self.move else {}),
                "repos": self.repos}

    def json(self):
        return json.dumps(self.data())


def listed(text):
    return [part.strip() for part in text.split(",") if part.strip()]


def adopt_problems(adopt):
    """Each way an adopt object breaks epicycle.json's schema, or holds the pin epc install writes."""
    found = config.problems(adopt)
    return found + [f"{key} is the pin epc install writes; drop it" for key in config.PIN if key in adopt]


def answers_of(text):
    """The Answers of text, the JSON on stdin; refuses JSON that is no object of the answers' keys."""
    try:
        data = json.loads(text)
    except ValueError as error:
        raise Failure(f"the answers on stdin are no JSON: {error}; pass one object, as epc setup prints it") from None
    if not isinstance(data, dict):
        raise Failure("the answers on stdin are no JSON object; pass one, as epc setup prints it")
    for key in data:
        if key not in ANSWER_KEYS:
            raise Failure(f"unknown key {key}; the answers hold dir, move and repos")
    folder = data.get("dir")
    if folder is not None and not config.non_empty(folder):
        raise Failure("dir is no path; set it to the workspace's folder")
    moves = data.get("move", {})
    if not isinstance(moves, dict):
        raise Failure("move is no object; map each entry's name to its path in the workspace")
    for entry, target in moves.items():
        if not entry or "/" in entry or entry in (".", ".."):
            raise Failure(f"move.{entry} is no entry's name; name an entry of the folder")
        if not config.non_empty(target) or Path(target).is_absolute() or ".." in Path(target).parts:
            raise Failure(f"move.{entry} lies outside the workspace; give a path relative to its folder")
    repos = data.get("repos", {})
    if not isinstance(repos, dict):
        raise Failure("repos is no object; map each repo's name to its answers")
    keys = ", ".join(REPO_KEYS)
    for name, entry in repos.items():
        if not config.names_repo_folder(name):
            raise Failure(f"repos.{name} is no repo name; a name takes {config.REPO_NAME_RULE}")
        if not isinstance(entry, dict):
            raise Failure(f"repos.{name} is no object; give it {keys}")
        for key in entry:
            if key not in REPO_KEYS:
                raise Failure(f"unknown key repos.{name}.{key}; a repo's answers hold {keys}")
        if "url" in entry and not config.non_empty(entry["url"]):
            raise Failure(f"repos.{name}.url is empty; give the repo's URL")
        adopt = entry.get("adopt", {})
        if adopt is not False and not isinstance(adopt, dict):
            raise Failure(f"repos.{name}.adopt is neither false nor an object; set it false or to {layout.CONFIG}'s "
                          "keys")
        found = adopt_problems(adopt) if isinstance(adopt, dict) else []
        if found:
            raise Failure(f"repos.{name}.adopt: " + "; ".join(found))
        if entry.get("skip_setup", True) is not True:
            raise Failure(f"repos.{name}.skip_setup is {json.dumps(entry['skip_setup'])}; set it true or drop it")
    return Answers(folder, {name: dict(entry) for name, entry in repos.items()}, dict(moves))


def read_answers(mode):
    """The Answers on stdin, read to its end; refuses a terminal or an empty stdin, naming the heredoc."""
    stream = sys.stdin
    text = "" if stream is None or stream.closed or stream.isatty() else stream.read()
    if not text.strip():
        source = "the JSON epc setup --plan prints" if mode == "apply" else "the JSON"
        raise Failure(f"--{mode} reads the answers as JSON on stdin; pass {source} in a heredoc: epc setup --{mode} "
                      "<<'EOF', the JSON, then EOF")
    return answers_of(text)


def commands_of(data):
    """(check.commit, check.merge, checkout) of a parsed epicycle.json; None where it breaks the schema."""
    try:
        held = config.Config(data)
    except config.ConfigError:
        return None
    return held.check_commit, held.check_merge, held.checkout


def adopt_commands(adopt):
    """(check, checkout setup) of an adopt object; None for each it lacks."""
    try:
        held = config.Config(adopt)
    except config.ConfigError:
        return None, None
    return held.check_commit, held.checkout.get("setup")


# --- the host ----------------------------------------------------------------------------------


class Host:
    """GitHub as setup reads it: gh on PATH, a Session where a token is at hand."""

    def __init__(self):
        self.gh = shutil.which("gh") is not None
        self.github = provider.PROVIDERS[0]
        try:
            self.session = provider.session_of(self.github)
        except provider.HostError:
            self.session = None

    def offer(self, url):
        """(the status of the repo at url that takes no adoption offer, why the host went unread), each
        None where none holds: no origin, off GitHub, a fork, no write access, not found, its default
        branch already holding epicycle.json."""
        if not url:
            return NO_ORIGIN, None
        host, name = provider.provider(url)
        if host is None:
            return OFF_GITHUB, None
        try:
            data = self.session.repo(name)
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
            return None, f"unread on GitHub: {error}"
        return None, None

    def adoption(self, urls):
        """(the open adoption issue of a trusted author in the first of urls' GitHub repos holding one,
        why the issues went unread); each None where none holds. A repo GitHub does not find holds none."""
        names = [name for host, name in map(provider.provider, (url or "" for url in urls)) if host is not None]
        for name in names:
            try:
                for item in self.session.open_items(name):
                    if item.kind == "issue" and item.title == ISSUE_TITLE and self.session.trusted(name, item.author):
                        return Adoption.of(item), None
            except provider.HostError as error:
                if error.status == 404:
                    continue
                return None, f"unread: {error}"
        return None, None

    def pull(self, url):
        """(the newest PR of the adoption feature in the GitHub repo at url, why its PRs went unread),
        each None where none holds."""
        host, name = provider.provider(url or "")
        if host is None:
            return None, None
        try:
            found = self.session.head_pulls(name, FEATURE)
        except provider.HostError as error:
            return None, f"its PRs are unread on GitHub: {error}"
        return (found[-1] if found else None), None


def prerequisite_lines(host, python=tuple(sys.version_info[:2])):
    """One status line per prerequisite missing or too old, each naming its fix: Python at
    PYTHON_FLOOR, gh on PATH and logged in, its token accepted. bin/epc refuses a git below
    config.GIT_FLOOR first."""
    floor = ".".join(map(str, PYTHON_FLOOR))
    out = []
    if python < PYTHON_FLOOR:
        out.append(f"python3: {'.'.join(map(str, python))}, below {floor}; install Python {floor} or later")
    if not host.gh:
        out.append(f"gh: not found; install it from {GH_INSTALL}, then run gh auth login")
        return out
    try:
        if host.session is not None and host.session.token_user is not None:
            return out
    except provider.HostError as error:
        if error.status != 401:
            return out + [f"gh: its login went unread: {error}; run epc setup once GitHub answers"]
    return out + ["gh: logged out; run gh auth login"]


def web_url(details):
    """The page of a PR or issue on GitHub."""
    return f"https://github.com/{details.repo}/{'pull' if details.kind == 'pr' else 'issues'}/{details.number}"


def parsed(text):
    """(the Repos line's repos, repo -> (task id, status) of each task line) of an adoption
    issue's body."""
    repos, tasks = [], {}
    lines = body.lines_of(text)[0]
    for line in (lines[index] for index in body.unfenced(lines)):
        if REPOS_LINE.fullmatch(line):
            repos = listed(REPOS_LINE.fullmatch(line)[1])
        elif TASK_LINE.fullmatch(line):
            number, repo, status = TASK_LINE.fullmatch(line).groups()
            tasks.setdefault(repo, (number, status.strip()))
    return repos, tasks


@dataclass
class Adoption:
    """The open adoption issue, as its body reads."""

    issue: object  # its provider.Details
    repos: list  # its Repos line
    tasks: dict  # repo -> (task id, status) of its line under Tasks

    @classmethod
    def of(cls, issue):
        return cls(issue, *parsed(issue.body))

    @property
    def url(self):
        return web_url(self.issue)

    @property
    def adopting(self):
        """Its Repos less those Ended."""
        return [repo for repo in self.repos if not self.tasks.get(repo, ("", ""))[1].startswith(ENDED)]

    @property
    def ended(self):
        """Its Repos whose task line reads Ended."""
        return [repo for repo in self.repos if repo not in self.adopting]


def following_task(text, number, name):
    """The task id of name after the last task under Tasks of text, the body of the issue number:
    <name>#<number>.<k>."""
    held = [int(task.rpartition(".")[2]) for task in tracking.task_lines(body.lines_of(text)[0])
            if task.rpartition("#")[2].startswith(f"{number}.") and task.rpartition(".")[2].isdigit()]
    return f"{name}#{number}.{max(held, default=0) + 1}"


@dataclass
class Repo:
    """A repo setup reads."""

    name: str  # its name in the workspace
    url: str  # its origin
    local: bool  # cloned here; a repo yet to clone takes no check
    skip: str = None  # its status where it takes no adoption offer
    unread: str = None  # why the host went unread
    primary: Path = None  # its primary checkout, in a workspace
    stage: str = None  # its progress in the adoption, in a workspace
    pull: object = None  # its adoption PR's provider.Details
    task: str = None  # its task id in the adoption issue
    workspace: object = None  # the layout.Workspace holding it, in a workspace
    remote: bool = None  # whether its origin holds the adoption's feature branch; None until read
    added: bool = False  # given a url, the workspace yet to add it

    @property
    def offered(self):
        return self.skip is None

    @property
    def task_branch(self):
        return worktree.task_branch(FEATURE, self.task) if self.task else None

    @property
    def task_worktree(self):
        return layout.path(self.workspace, self.name, FEATURE, self.task)

    def filled(self, text):
        """text with {name}, {url} (its PR), {branch} (its task branch) and {end} (the command ending its
        adoption) filled in."""
        return text.format(name=self.name, url=web_url(self.pull) if self.pull else None, branch=self.task_branch,
                           end=end_command(self.name))

    def progress(self):
        """Its stage in the adoption, as plain setup names it; None before its task branch."""
        return self.filled(PROGRESS[self.stage]) if self.stage in PROGRESS else None

    def line(self):
        where = f" ({self.url})" if self.url else ""
        status = "; ".join(filter(None, (self.progress() or self.skip, self.unread))) or NOT_SET_UP
        return f"{self.name}{where}: {status}"


# --- the folder --------------------------------------------------------------------------------


@dataclass
class State:
    """The folder setup runs in, outside a workspace.

    kind     one of the States
    folder   where setup runs
    plan     the convert Plan; None where nothing converts yet
    repos    the repos the workspace holds once built
    convert  the epc convert command the plan runs
    primary  a linked worktree's primary checkout
    others   the folder's entries beside its checkouts and bare repos, dotfiles and the workspace's own aside
    top      the checkout's top, where folder sits in a checkout

    In a workspace, folder is its root, and:
    workspace  its layout.Workspace
    adoption   the open Adoption; None where none is open
    unread     why the adoption issue went unread, as "the adoption issue <unread>"; None where it was read
    doctor     the pinned release's Doctor
    update     the newest release, where the workspace's pin predates it
    """

    kind: str
    folder: Path
    plan: object = None
    convert: str = "epc convert --worktrees"
    repos: list = field(default_factory=list)
    primary: Path = None
    others: list = field(default_factory=list)
    top: Path = None
    workspace: object = None
    adoption: object = None
    unread: str = None
    doctor: object = None
    update: str = None

    @property
    def home(self):
        return self.top or self.folder


def entries(folder):
    return sorted(entry.name for entry in folder.iterdir())


def checkout_folders(folder, held):
    """The entries of folder holding the checkouts held: each one there, and main for those in it."""
    names = {found.name for found in held if found.parent == folder}
    return names | ({layout.PRIMARY} if any(found.parent == folder / layout.PRIMARY for found in held) else set())


def linked_primary(top):
    """The primary checkout of the linked worktree at top; None for any other checkout."""
    gitdir = layout.gitdir_of(top)
    if gitdir is None or not layout.is_linked(gitdir):
        return None
    common = layout.common_dir(gitdir)
    return common.parent if common.name == ".git" else None


def target_dir(folder, answers):
    """The dir answers name, where it is a folder other than folder; else None."""
    if answers.dir is None or (folder / answers.dir).resolve() == folder.resolve():
        return None
    return answers.dir


def examine(folder, answers):
    """The State of folder, outside a workspace; its plan built from answers where it converts."""
    top = layout.checkout_root(folder)
    common = workspace.bare_common(top, folder)
    if top is not None and common is None and not workspace.is_primary(top):
        primary = linked_primary(top)
        if primary is not None:
            return State(LINKED, folder, primary=primary)
    if common is not None or top is not None:
        return State(BARE if common is not None else CLONE, folder, plan=in_place_plan(folder), top=top)
    names = entries(folder)
    if not names:
        return State(EMPTY, folder)
    held = workspace.held_checkouts(folder)
    bares = bare_folders(folder)
    if not held and not bares:
        return State(FILES, folder, others=[name for name in names if not name.startswith(".") and name not in OWN])
    kept = checkout_folders(folder, held + bares)
    others = [name for name in names if not name.startswith(".") and name not in kept and name not in OWN]
    target = target_dir(folder, answers)
    if target is None:
        return State(CHECKOUTS, folder, plan=in_place_plan(folder), others=others)
    paths = [os.path.relpath(found, folder) for found in held]
    command = shlex.join(["epc", "convert", "--worktrees", *paths, "--dir", target])
    specs = [workspace.spec(path, url=False) for path in paths]
    plan = workspace.Plan(*workspace.joined(specs, target, folder), worktrees=True, rerun=command)
    plan.refusals = list({str(refusal): refusal for refusal in
                          [*workspace.bare_in_folder(folder), *plan.refusals]}.values())
    return State(CHECKOUTS, folder, plan=plan, convert=command, others=others)


def bare_folders(folder):
    """The folders of folder, and of its main, that are a bare repo or a checkout of one, as
    workspace.bare_in_folder reads them."""
    primary = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    held += [] if workspace.is_primary(primary) else layout.subfolders(primary, dot=False)
    return [sub for sub in held if workspace.bare_common(sub if (sub / ".git").exists() else None, sub) is not None]


def in_place_plan(folder):
    """The Plan converting the checkout holding folder, or the folder of checkouts, in place, as epc
    convert --worktrees does."""
    root, moves, refused = workspace.in_place(folder)
    return workspace.Plan(root, None, moves, refused, worktrees=True, rerun="epc convert --worktrees")


# --- the workspace ------------------------------------------------------------------------------


@dataclass
class Doctor:
    """The pinned release's epc doctor of the workspace, its lines less the epc doctor: prefix."""

    problems: list
    notices: list
    # the unmanaged repos' primary folders, which adoption gives a check
    unmanaged: list = field(default_factory=list)
    names: dict = field(default_factory=dict)  # each repo's name by its primary folder

    @property
    def passed(self):
        return not self.problems

    def fixes(self):
        """The commands --apply runs at the root for the lines naming them."""
        lines = self.problems + self.notices
        return [command for command, named in FIXES if any(named.search(line) for line in lines)]

    def fixed(self, line):
        return any(named.search(line) for _, named in FIXES)

    def adopts(self, line):
        """Whether line names an unmanaged repo's missing check, which its adopt object's check
        answers."""
        return line.split(":", 1)[0] in self.unmanaged and bool(DOCTOR["no check"].search(line))

    def items(self):
        """The lines no fix covers, settings lines and unmanaged repos' missing checks aside, each the
        agent's item."""
        return [line for line in self.problems + self.notices
                if not self.fixed(line) and not self.on_settings(line) and not self.adopts(line)]

    @staticmethod
    def on_settings(line):
        """Whether line names a repo's settings on the host, which epc host setup applies."""
        return bool(DOCTOR["differs"].search(line) or DOCTOR["unread"].search(line))

    def repos_of(self, *patterns):
        """The repos, by name, of the notices matching each pattern of DOCTOR."""
        folders = (line.split(":", 1)[0] for line in self.notices
                   if all(DOCTOR[pattern].search(line) for pattern in patterns))
        return list(dict.fromkeys(self.names.get(folder, folder) for folder in folders))

    def unread(self):
        """The repos whose settings on the host want admin access to read: the user's to apply."""
        return self.repos_of("unread", "admin")

    def settings(self):
        """The repos whose settings on the host differ from the kit's, all read: the agent's to apply."""
        unread = self.unread()
        return [name for name in self.repos_of("differs") if name not in unread]

    def user_items(self):
        """The user's items: epc host setup for each repo whose settings want admin access to read."""
        return [f"{name}'s settings unread without admin access: an admin runs epc host setup" for name in self.unread()]

    def settings_items(self):
        """The agent's items: epc host setup for each repo whose settings differ, on the user's word."""
        return [f"{settings_step([name])}, on the user's word" for name in self.settings()]

    def shown(self):
        """The lines setup relays: each but an unmanaged repo's missing check and settings left unread
        for a reason other than admin access."""
        return [line for line in self.problems + self.notices if not self.adopts(line)
                and (not DOCTOR["unread"].search(line) or DOCTOR["admin"].search(line))]

    @property
    def pending(self):
        """Whether a fix or an item waits."""
        return bool(self.fixes() or self.items() or self.settings() or self.unread())


def run_doctor(held):
    """The Doctor of the pinned release's epc doctor at the workspace's root."""
    try:
        tree = launcher.pinned_tree(held)
    except launcher.Failure as error:
        return Doctor([str(error)], [])
    env = {key: value for key, value in os.environ.items() if key != launcher.INSTALLER}
    run = subprocess.run([str(tree / launcher.COMMAND), "doctor"], cwd=held.root, capture_output=True, text=True,
                         env=env, stdin=subprocess.DEVNULL)

    prefix = DOCTOR["prefix"]
    errors = [line for line in run.stderr.splitlines() if line.strip()]
    if run.returncode != 0 and (not errors or any(not prefix.match(line) for line in errors)):
        return Doctor([f"epc doctor exited {run.returncode}" + (f": {errors[-1]}" if errors else "")], [])
    problems = [line[prefix.match(line).end():] for line in errors if prefix.match(line)]
    problems = [line for line in problems if not DOCTOR["failed"].fullmatch(line)]
    notices = [line[prefix.match(line).end():] if prefix.match(line) else line for line in run.stdout.splitlines()
               if line.strip() and not DOCTOR["ok"].search(line)]
    return Doctor(problems, notices)


def running_release():
    """The release of the kit tree running setup: a workspace's version folder, or a cache folder of
    a commit the cache lists as a release; None for any other tree."""
    tree = Path(__file__).resolve().parents[2]
    if tree.parent.name == layout.VERSIONS and launcher.RELEASE.fullmatch(tree.name):
        return tree.name
    if not launcher.COMMIT.fullmatch(tree.name):
        return None
    releases = launcher.Releases()
    prefix = releases.tag_entry("")[:-len(".commit")]
    try:
        found = list(releases.cache.glob(f"{prefix}*.commit"))
    except OSError:
        return None
    for entry in found:
        version = entry.name[len(prefix):-len(".commit")]
        try:
            if launcher.RELEASE.fullmatch(version) and entry.read_text(encoding="utf-8").strip() == tree.name:
                return version
        except (OSError, UnicodeDecodeError):
            continue
    return None


def examine_workspace(root, host):
    """The State of the workspace at root and its Repos."""
    held = layout.read_workspace(root)
    origins = {name: entry.get("remotes", {}).get("origin") if isinstance(entry, dict) else None
               for name, entry in held.repos.items()}
    adoption, unread = host.adoption(origins.values())
    running = running_release()
    pinned = launcher.release_key(held.version)
    update = running if pinned and running and pinned < launcher.release_key(running) else None
    state = State(WORKSPACE, Path(root), workspace=held, adoption=adoption, unread=unread, doctor=run_doctor(held),
                  update=update)
    repos = [workspace_repo(state, name, origins[name], host) for name in held.repos]
    state.doctor.unmanaged = [os.path.relpath(repo.primary, state.folder) for repo in repos if repo.stage != ADOPTED]
    state.doctor.names = {os.path.relpath(repo.primary, state.folder): repo.name for repo in repos}
    return state, repos


def workspace_repo(state, name, url, host):
    """The Repo of name in the workspace, with its adoption offer and its progress."""
    primary = layout.path(state.workspace, name)
    local = (primary / ".git").exists()
    if local and (primary / layout.CONFIG).is_file():
        return Repo(name, url, local, SET_UP, primary=primary, stage=ADOPTED, workspace=state.workspace)
    skip, unread = host.offer(url)
    repo = Repo(name, url, local, skip, unread, primary=primary, workspace=state.workspace)
    adoption = state.adoption
    if skip == SET_UP:
        repo.stage, repo.skip = MERGED, PROGRESS[MERGED]
    if adoption is None or name not in adoption.adopting:
        if repo.offered and repo.stage is None and remote_branch(repo):
            read_pull(repo, host)
        return repo
    repo.task = adoption.tasks.get(name, (None, ""))[0]
    read_pull(repo, host)
    if repo.pull is not None and repo.pull.state == "closed" and not owned(repo, repo.pull):
        repo.pull = None
    if repo.pull is not None:
        repo.stage = {"merged": MERGED, "closed": CLOSED}.get(repo.pull.state, OPEN)
    elif local and holds(repo, f"refs/heads/{FEATURE}"):
        repo.stage = LANDED
    elif repo.task and local and worktree.has_ref(primary, f"refs/heads/{repo.task_branch}"):
        repo.stage = TASK if holds(repo, f"refs/heads/{repo.task_branch}") else BRANCH
    return repo


def read_pull(repo, host):
    """Reads repo's adoption PR onto it, and why its PRs went unread."""
    repo.pull, unread = host.pull(repo.url)
    repo.unread = repo.unread or unread


# --- reading the repos --------------------------------------------------------------------------


def read_repos(state, answers, host):
    """The Repos of the workspace state builds: each checkout the plan converts, each checkout without
    origin, then each repo given a url that it lacks, each with its adoption offer."""
    out = []
    for move in state.plan.moves if state.plan is not None else ():
        url = state.plan.remotes.get(move.name, {}).get("origin")
        out.append(Repo(move.name, url, True, *host.offer(url)))
    named = {repo.name for repo in out}
    out += [Repo(path.name, None, True, NO_ORIGIN) for path in unoriginal(state) if path.name not in named]
    return out + url_repos(out, answers, host)


def unoriginal(state):
    """The checkouts of the folder without origin."""
    if state.kind == CLONE:
        held = [state.top]
    elif state.kind == CHECKOUTS:
        held = workspace.held_checkouts(state.folder)
    else:
        held = []
    return [path for path in held if workspace.read_git("remote", "get-url", "origin", cwd=path) is None]


def url_repos(repos, answers, host):
    """A Repo for each repo answers give a url that repos lack: the workspace adds it."""
    held = {repo.name for repo in repos}
    return [Repo(name, url, False, *host.offer(url), added=True) for name, url in answers.urls.items()
            if name not in held]


def workspace_root(state, answers):
    """The folder of the workspace the plan builds; None where it is unknown."""
    if state.kind == WORKSPACE:
        return state.folder
    if state.kind in (EMPTY, FILES, CHECKOUTS):
        target = target_dir(state.folder, answers)
        return state.folder if target is None else Path(os.path.normpath(state.folder / target))
    return state.plan.root if state.plan is not None else None


def refusals(state):
    """The convert refusals standing."""
    return list(state.plan.refusals) if state.plan is not None else []


def refusal_lines(found):
    return [f"refused: {refusal} (the {'user' if refusal.user else 'agent'}'s fix)" for refusal in found]


# --- the questions ------------------------------------------------------------------------------


def candidates(repos):
    """The repos adoption may take: each offered."""
    return [repo for repo in repos if repo.offered]


def default_adopt(state, repos):
    """The repos adopt defaults to: the open adoption's repos, else every repo offered."""
    offered = [repo.name for repo in candidates(repos)]
    if state.adoption is not None:
        return [name for name in state.adoption.adopting if name in offered + progressed(state, repos)]
    return offered


def outside_adoption(state, repos):
    """The repos offered that the open adoption leaves out, Ended ones aside: each the adopt question
    offers to join it."""
    return [repo for repo in candidates(repos) if repo.name not in state.adoption.repos and repo.stage is None]


def joins_adoption(state, repos, answers):
    """Whether answers adopt a repo outside the open adoption, which nothing ran for yet."""
    names = {repo.name for repo in outside_adoption(state, repos)}
    return any(name in names for name in answers.adopted or ())


def progressed(state, repos):
    """The repos whose default branch holds epicycle.json: an adoption's progress, with no step left."""
    return [repo.name for repo in repos if repo.stage in (MERGED, ADOPTED)]


def adopt_question(state, repo):
    """(text, default, key) of the question whether to adopt repo."""
    key = f"repos.{repo.name}.adopt"
    if state.adoption is not None:
        return (f"Adopt the epicycle workflow in {repo.name}, joining the open adoption {state.adoption.url}",
                "unmanaged (false)", key)
    return f"Adopt the epicycle workflow in {repo.name}, or leave it unmanaged", "adopt ({})", key


def asks_url(state):
    """Whether setup asks for the URLs of repos to clone: outside a workspace, or in one without repos."""
    return state.kind != WORKSPACE or not state.workspace.repos


def questions(state, repos):
    """(text, default, JSON key) of each question state calls for."""
    out = []
    if asks_url(state):
        out.append(("The URL of each repo to clone into the workspace, by its name", "none", "repos.<name>.url"))
        out.append(("Adopt the epicycle workflow in each repo cloned from a URL, or leave it unmanaged",
                    "adopt ({}) where it can", "repos.<name>.adopt"))
    asked = candidates(repos) if state.adoption is None else outside_adoption(state, repos)
    offered = asked if state.adoption is None else [repo for repo in candidates(repos) if repo in asked or (
        repo.name in state.adoption.adopting and repo.stage in (None, BRANCH))]
    for repo in offered:
        if repo in asked:
            out.append(adopt_question(state, repo))
        if not repo.local or repo.stage not in (None, BRANCH, TASK):
            continue
        out.append((f"{repo.name}'s check: a command run from its root on every commit; propose one from its CI, "
                    "scripts and docs", "none", f"repos.{repo.name}.adopt.check.commit"))
        out.append((f"{repo.name}'s checkout setup: a command run in each new checkout; propose one from its docs",
                    "none", f"repos.{repo.name}.adopt.checkout.setup"))
    if "move" in TAKES[state.kind]:
        out += [(f"Where to move {entry}, a path in the workspace, or leave it where it is", "it stays",
                 f"move.{entry}") for entry in state.others]
    if "dir" in TAKES[state.kind]:
        out.append(("The workspace's folder", f"this folder, {state.folder}", "dir"))
    return out


def found_lines(state, repos):
    """The state as found: the entries beside the checkouts, the repos, and in a workspace the
    adoption and doctor's lines."""
    out = [f"found: {state.folder}, {state.kind}"]
    if state.others:
        out.append(f"  entries beside the checkouts: {', '.join(state.others)}")
    out += [f"  {repo.line()}" for repo in repos]
    if state.adoption is not None:
        out.append(f"  adoption issue {state.adoption.url}: adopting {', '.join(state.adoption.adopting) or 'none'}")
    elif state.unread:
        out.append(f"  adoption issue: {state.unread}")
    doctor = state.doctor
    if doctor is not None:
        shown = doctor.shown()
        out += [f"  epc doctor: {line}" for line in shown] or (["  epc doctor: passes"] if doctor.passed else [])
    return out


def ask(state, repos):
    """The lines of plain setup: the state, the repos without a check, the action items, then the
    questions as one block and the default answers where the closing runs --plan; nothing to do where
    the default plan holds no step and setup asks no question."""
    out = found_lines(state, repos)
    found = refusals(state)
    if found:
        return out + refusal_lines(found) + [closing(state, repos, Answers(), ASK)]
    out += no_check_lines(state, repos) + item_lines(state, repos, ())
    asked = questions(state, repos)
    line = closing(state, repos, Answers(), ASK, asked)
    if line is None:
        return out + [NOTHING]
    if asked:
        out += ["Questions:"] + [f"  {number}. {text}. Default: {default}. Key: {key}"
                                 for number, (text, default, key) in enumerate(asked, 1)]
    if "--plan" in line:
        out.append(f"Default answers: {defaults(state, repos, Answers()).json()}")
    return out + [line]


# --- the plan -----------------------------------------------------------------------------------


def same_repo(url, origin):
    """Whether url and origin name one repo: its owner/name on the host, else the same text."""
    if not origin:
        return False
    (host, name), (held, held_name) = provider.provider(url), provider.provider(origin)
    if host is not None and held is not None:
        return host == held and name.lower() == held_name.lower()
    return url == origin


def why_unoffered(repo):
    """Why repo takes no adoption, as a sentence naming it."""
    return WHY[repo.skip].format(name=repo.name)


def misfit(what, fix, mode):
    """The refusal of an answer that fits no part of the state: its fix in --plan; in --apply, where
    the live state changed since the plan, --plan."""
    return Failure(f"{what}; {fix if mode != APPLY else 'run epc setup --plan'}")


def check_answers(state, answers, repos, mode):
    """Refuses, in one line, an answer that fits no part of the state."""
    folder, kind, takes = state.folder, state.kind, TAKES[state.kind]
    for key in ("dir", "move"):
        if getattr(answers, key) and key not in takes:
            raise misfit(f"{key}: {folder} is {kind}, which takes no {key}", "drop it", mode)
    moves_of(state, answers, mode)
    named = {repo.name: repo for repo in repos}
    here = [name for name, repo in named.items() if not repo.added]
    for name, url in answers.urls.items():
        if "url" not in takes:
            raise misfit(f"repos.{name}.url: {folder} is {kind}, which takes no url", "drop it", mode)
        if name in here and not same_repo(url, named[name].url):
            held = f"'s origin here is {named[name].url}" if named[name].url else " here has no origin"
            raise misfit(f"repos.{name}.url: {name}{held}", "drop the url", mode)
    for name in answers.repos:
        if name not in named:
            raise misfit(f"repos.{name}: no repo {name} here", f"name one of {', '.join(here) or 'none'}, or give "
                                                                "its url", mode)
    offered = {repo.name for repo in candidates(repos)}
    adoption = state.adoption
    for name in answers.adopted:
        repo = named[name]
        if adoption is not None and name in adoption.ended:
            raise misfit(f"repos.{name}.adopt: {name}'s adoption is {ENDED}", "set it false", mode)
        if name not in offered and name not in progressed(state, repos):
            raise misfit(f"repos.{name}.adopt: {why_unoffered(repo)}", "set it false", mode)
        if answers.adopting(name) and not repo.local:
            raise misfit(f"repos.{name}.adopt: {name} is yet to clone and takes no keys now",
                         "adopt it with {}; the agent proposes its check on its PR", mode)
    for name in adoption.adopting if adoption is not None else ():
        if name not in offered:
            continue
        if answers.repos.get(name, {}).get("adopt") is False:
            raise misfit(f"repos.{name}.adopt is false, yet {name} is in the open adoption {adoption.url}",
                         f"adopt it, or on the user's word end its adoption: {end_command(name)}", mode)
        if mode == APPLY and name not in answers.repos:
            raise misfit(f"repos.{name}: the answers leave out {name} of the open adoption {adoption.url}", "", mode)
    for name in answers.adopted if mode == PLAN else ():
        repo, adopt = named[name], answers.adopting(name)
        if adopt and repo.stage == TASK and checked(repo):
            data = config_at(repo, f"refs/heads/{repo.task_branch}")
            check, setup = committed(repo)
            if commands_of(merged(data, adopt)) != commands_of(data):
                held = "; ".join(filter(None, (f"checkout setup {setup}" if setup else None,
                                               f"check {check}" if check else "no check")))
                raise misfit(f"repos.{name}.adopt: its task branch {repo.task_branch} committed {held} in "
                             f"{layout.CONFIG}, which stands", "adopt it with {}", mode)


def movable(state):
    """The entries a move takes: outside a workspace, those beside the checkouts; in one, each root
    entry outside the workspace's own and the branch folders, dotfiles aside."""
    if state.kind != WORKSPACE:
        return state.others
    repos = state.workspace.repos
    return [name for name in entries(state.folder) if not name.startswith(".") and name not in OWN
            and not any((state.folder / name / repo / ".git").exists() for repo in repos)]


def moves_of(state, answers, mode):
    """(each move left as (entry, source, place), a line for each move left elsewhere) of answers'
    moves; refuses, in one line, a move that fits no part of the state, before any move runs. In a
    built workspace, a move whose entry is gone and whose place exists is done."""
    folder, root = state.folder, workspace_root(state, answers)
    built = layout.find_workspace(root) == root.resolve()
    entries_held, out, elsewhere, places = movable(state), [], [], {}
    for entry, target in answers.move.items():
        norm = os.path.normpath(target)
        parts = Path(norm).parts
        source, place = folder / entry, root / norm
        if norm == "." or not parts:
            raise misfit(f"move.{entry}: {target} names the workspace's folder", "name a path inside it", mode)
        if place == source:
            continue
        if built and not (source.exists() or source.is_symlink()):
            if place.exists() or place.is_symlink():
                continue
            if state.kind == WORKSPACE:
                elsewhere.append(f"move.{entry}: {folder} holds no {entry}; skipped")
                continue
        if entry not in entries_held:
            raise misfit(f"move.{entry}: {folder} holds no entry {entry} that setup moves",
                         f"name one of {', '.join(entries_held) or 'none'}", mode)
        if parts[0] in OWN:
            raise misfit(f"move.{entry}: {place} lies in the workspace's own", "name a free path", mode)
        if root == folder and parts[0] in answers.move:
            raise misfit(f"move.{entry}: {place} lies in the moved entry {parts[0]}", "name a free path", mode)
        if source in place.parents:
            raise misfit(f"move.{entry}: {place} lies in {entry}", "name a free path", mode)
        if place.exists() or place.is_symlink():
            raise misfit(f"move.{entry}: {place} exists", "name a free path", mode)
        blocking = next((held for held in reversed(list(place.parents)[:len(parts) - 1])
                         if (held.exists() or held.is_symlink()) and not held.is_dir()), None)
        if blocking is not None:
            raise misfit(f"move.{entry}: {blocking} is no folder", "name a free path", mode)
        for other, held in places.items():
            if held == norm or Path(norm).is_relative_to(held) or Path(held).is_relative_to(norm):
                raise misfit(f"move.{other} and move.{entry} name one path", "name a free path for each", mode)
        places[entry] = norm
        out.append((entry, source, place))
    return out, elsewhere


def defaults(state, repos, answers):
    """answers with each default filled in: dir, and the adopt of each repo the workspace takes."""
    adopting = default_adopt(state, repos)
    given = answers.repos
    out = {repo.name: dict(given.get(repo.name, {})) for repo in repos}
    out.update((name, dict(entry)) for name, entry in given.items() if name not in out)
    for name, entry in out.items():
        entry.setdefault("adopt", {} if name in adopting else False)
    return Answers(answers.dir, out, dict(answers.move))


def resolved(state, answers, repos):
    """answers with each default filled in; refuses an answer that fits no part of the state."""
    check_answers(state, answers, repos, PLAN)
    return defaults(state, repos, answers)


def plan_closing(state, repos, answers, held=(), pending=True):
    """The line closing a plan: the user's confirmation and the --apply command where --apply has steps
    pending, else the next step."""
    line = closing(state, repos, answers, PLAN, held=held)
    if line and line.startswith(CONFIRM):
        return [line]
    if pending or not line:
        return [confirm_line(answers, held)]
    return [line] + ([apply_command(answers)] if line.endswith(PLAN_COMMAND) else [])


def restart(env, root, folder):
    """The step after the building, up to the command it runs: resuming this conversation in the
    workspace root where the session's folder is root and the agent is known, else a fresh session there."""
    resume = resume_step(env, root) if root == folder else None
    if resume is None:
        return f"open a new agent session in {root} and run"
    step, named = resume
    there = "there" if named else f"in {root}"
    return f'{step}, then say "continue setup"; or open a new session {there} and run'


def adoption_steps(state, repos, answers):
    """The plan's adoption steps: the issue to open, the repos with setup's steps left, each repo's
    steps, those adopted already and those skipped."""
    adopted = [repo for repo in repos if repo.name in answers.adopted]
    adopting = working(repos, answers.adopted)
    steps = []
    if adopting and state.adoption is None:
        steps.append(f"open the adoption issue in {provider.provider(adopting[0].url)[1]}")
    built = [repo for repo in adopting if unbuilt(repo, answers)]
    if built:
        unread = [repo.name for repo in built if repo.unread]
        waits = f", once setup reads {', '.join(unread)}" if unread else ""
        steps.append(f"adopt {', '.join(repo.name for repo in built)} on {FEATURE}{waits}")
    steps += [f"{repo.name}: {remaining(repo, answers)}" for repo in adopting]
    steps += [f"{repo.name}: {repo.skip}; no step" for repo in adopted if repo.stage == ADOPTED]
    if not adopted:
        steps.append("adopt no repo")
    return steps + [SKIPPED.format(name=repo.name, why=repo.skip.removeprefix(UNMANAGED)) for repo in repos
                    if repo.skip and repo.stage not in (ADOPTED, MERGED)]


def plan_lines(state, answers, repos, env):
    """Every step --apply takes, then the closing line; the refusals in its place where any
    stands."""
    root = workspace_root(state, answers)
    out = found_lines(state, repos)
    out.append("the plan:")
    steps = []
    if state.plan is None:
        steps.append(f"{root} becomes the workspace: " + shlex.join(["epc", "init", *filter(None, [
            target_dir(state.folder, answers)])]))
    else:
        steps.append(f"convert{'' if target_dir(state.folder, answers) else ' in place'}: {state.convert}")
        steps += state.plan.lines(refusals=False)
    found = refusals(state)
    if found:
        return out + [f"  {step}" for step in steps] + refusal_lines(found) + [closing(state, repos, answers, PLAN)]
    steps += add_steps(root, repos)
    steps += move_steps(state, answers)
    steps.append(f"{restart(env, root, state.folder)} the command below")
    steps += adoption_steps(state, repos, answers)
    return out + [f"  {step}" for step in steps] + plan_closing(state, repos, answers)


def move_steps(state, answers):
    """The plan's step of each move left, and a line for each left elsewhere."""
    moves, elsewhere = moves_of(state, answers, PLAN)
    return [f"move {source} to {place}" for _, source, place in moves] + elsewhere


def add_steps(root, repos):
    """The steps adding each repo given a url to the workspace at root."""
    return ["epc repo add " + shlex.quote(clone_arg(repo.name, repo.url)) for repo in repos if repo.added]


# --- in a workspace -----------------------------------------------------------------------------


def remaining(repo, answers):
    """The plan's line of the adoption steps repo has left."""
    if repo.stage == CLOSED:
        return repo.filled(f"{CLOSED_PR}; the user reopens it (gh pr reopen {{url}}) or ends its adoption ({{end}})")
    if repo.stage in (LANDED, OPEN):
        return repo.progress() + "; next: the deliver skill"
    steps = {None: ["task worktree", "epc install"], BRANCH: ["epc install"]}.get(repo.stage, [])
    if repo.stage == TASK and checked(repo):
        check, setup = committed(repo)
    else:
        check, setup = adopt_commands(answers.adopting(repo.name))
    return commands_step(steps, setup, check, answers.skips_setup(repo.name))


def commands_step(steps, setup, check, skip):
    """The plan's line of a repo's adoption task: steps, then its checkout setup and check, each
    committed; skip saves the checkout setup unrun."""
    steps = steps + ([f"checkout setup `{setup}`" + (" saved unrun" if skip else "")] if setup else [])
    steps += [f"check `{check}`"] if check else []
    done = ", ".join(steps) + "; committed" if steps else "task committed"
    return done + ("" if check else "; no check: the agent proposes one on its PR")


def workspace_plan_lines(state, answers, repos):
    """Every step --apply takes in the workspace, then the closing line: the user's confirmation
    where nothing of the adoption ran yet; else the next step's command."""
    root = state.folder
    out = found_lines(state, repos)
    out.append("the plan:")
    adopting = working(repos, answers.adopted)
    held = blocked(state, adopting)
    steps = [f"first, the user {delete_item(repo, 'deletes')}" for repo in held]
    if state.update:
        steps.append(f"epc update: pin {state.update}, from {state.workspace.version}")
    steps += add_steps(root, repos) + move_steps(state, answers)
    steps += [f"{fix} (doctor's fix)" for fix in state.doctor.fixes()]
    steps += [f"the user's item: {item}"
              for item in state.doctor.user_items() + held_items(state, repos, joining=answers.adopted)]
    steps += [f"the agent's item: {item}" for item in state.doctor.settings_items()]
    steps += [f"the agent's item from epc doctor: {item}" for item in state.doctor.items()]
    if state.unread:
        steps.append(f"adoption issue: {state.unread}; rerun epc setup --plan once GitHub answers")
    steps += [f"{repo.name}: {SYNC_STEP}" for repo in repos if repo.stage == MERGED]
    steps += adoption_steps(state, repos, answers)
    closed = None if state.adoption is None else close_reason(adoption_close(
        state.adoption, repos, syncing=True, joining=answers.adopted))
    if closed:
        steps.append(f"close the adoption issue {state.adoption.url} as {closed}")
    pending = bool(state.update or add_steps(root, repos) or moves_of(state, answers, PLAN)[0] or state.doctor.fixes()
                   or any(repo.stage == MERGED for repo in repos) or closed
                   or any(unbuilt(repo, answers) for repo in adopting))
    return out + [f"  {step}" for step in steps] + plan_closing(state, repos, answers, held, pending)


# --- the building -----------------------------------------------------------------------------


def apply_command(answers):
    """The epc setup --apply command, its heredoc holding answers' JSON."""
    return f"epc setup --apply <<'EOF'\n{answers.json()}\nEOF"


def end_command(name):
    return f"epc setup --end {name}"


def clone_arg(name, url):
    """The [<name>=]<url> of the repo to clone, naming it where git names it otherwise."""
    try:
        same = workspace.repo_name(url) == name
    except workspace.Failure:
        same = False
    return url if same else f"{name}={url}"


def epc_argv():
    """The epc running each step: PATH's, which runs the release the workspace pins and the newest
    outside one, else this tree's."""
    found = shutil.which("epc")
    return [found] if found else [sys.executable, str(Path(__file__).resolve().parents[2] / launcher.COMMAND)]


def run_step(argv, cwd, rerun, shown=None, quiet=False, refuse=True):
    """Runs a building step in cwd, its output passed through, its command printed unless quiet; a
    failure refuses, naming rerun, unless refuse is false; its exit status."""
    shown = shown or shlex.join(argv)
    if not quiet:
        print(f"run: {shown}", flush=True)
    env = {**config.project_env(), config.IN_SETUP: "1"}
    ran = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL)
    if ran.returncode != 0 and refuse:
        raise Failure(f"{shown} exited {ran.returncode}; fix what it names, then run {rerun}")
    return ran.returncode


def run_epc(args, cwd, rerun):
    """Runs epc with args in cwd; a failure refuses, naming rerun."""
    return run_step([*epc_argv(), *args], cwd, rerun, shlex.join(["epc", *args]))


def build(state, answers, rerun):
    """Runs the plan's building step: epc init, or the conversion."""
    folder, target = state.folder, target_dir(state.folder, answers)
    if state.plan is None:
        return run_epc(["init", *filter(None, [target])], folder, rerun)
    if target is not None:
        return run_epc(shlex.split(state.convert)[1:], folder, rerun)
    os.chdir(state.home.parent)  # setup's own folder moves with the checkout
    return run_epc(["convert", "--worktrees"], state.home, rerun)


def add_and_move(root, answers, moves, rerun):
    """Adds each repo answers give a url that the workspace at root lacks, then makes moves, each
    (entry, source, place) moves_of checked."""
    held = layout.read_workspace(root).repos
    for name, url in answers.urls.items():
        if name not in held:
            run_epc(["repo", "add", clone_arg(name, url)], root, rerun)
    for _, source, place in moves:
        place.parent.mkdir(parents=True, exist_ok=True)
        source.rename(place)
        print(f"moved {source} to {place}", flush=True)


def apply(state, given, host, env):
    """The lines of --apply outside a workspace, building it: epc init or the conversion, epc repo add,
    the moves."""
    folder, root = state.folder, workspace_root(state, given)
    if root is not None and layout.find_workspace(root) == root.resolve():
        add_and_move(root, given, moves_of(state, given, APPLY)[0], AGAIN)
        return [f"found: {root.resolve()}, {WORKSPACE}", resume_line(env, root.resolve(), folder, given)]
    repos = read_repos(state, given, host)
    check_answers(state, given, repos, APPLY)
    found = refusals(state)
    if found:
        return found_lines(state, repos) + refusal_lines(found) + [closing(state, repos, given, APPLY)]
    moves = moves_of(state, given, APPLY)[0]
    build(state, given, AGAIN)
    add_and_move(root, given, moves, AGAIN)
    return [f"built the workspace {root}", resume_line(env, root, folder, given)]


def resume_line(env, root, folder, answers):
    """The closing of the building: the step after it, then the --apply command."""
    return f"Next, {restart(env, root, folder)}:\n{apply_command(answers)}"


def apply_workspace(held, given, host):
    """The lines of --apply in a workspace: epc repo add for each repo given a url it lacks, the moves
    left of the building; then the plan's epc update, doctor's fixes and the steps of each repo the
    answers adopt, up to each task's commit; then the action items."""
    state, repos = examine_workspace(held, host)
    answers = replace(given, dir=None)
    check_answers(state, answers, repos + url_repos(repos, answers, host), APPLY)
    moves, elsewhere = moves_of(state, answers, APPLY)
    add_and_move(state.folder, answers, moves, AGAIN)
    answers = replace(answers, move={})
    if answers.urls or moves:
        state, repos = examine_workspace(held, host)
    check_answers(state, answers, repos, APPLY)
    deleting = blocked(state, [repo for repo in repos if repo.name in answers.adopted])
    if deleting:
        before = "the adoption issue" if state.adoption is None else "its first step"
        return found_lines(state, repos) + [
            *[STALE_BRANCH.format(name=repo.name, before=before) for repo in deleting],
            "action items:",
            *[f"  the user: {delete_item(repo)}" for repo in deleting],
            closing(state, repos, answers, APPLY, held=deleting)]
    if state.update:
        run_epc(["update"], state.folder, AGAIN)
        state, repos = examine_workspace(held, host)
    fixes = state.doctor.fixes()
    for fix in fixes:
        run_epc(shlex.split(fix)[1:], state.folder, AGAIN)
    if fixes:
        state, repos = examine_workspace(held, host)
    if not awaits_github(state, repos, answers.adopted) and building(repos, answers.adopted):
        try:
            adopt(state, repos, answers, host, AGAIN)
        except Stopped as stop:
            return [str(stop)]
        state, repos = examine_workspace(held, host)
    if any(repo.stage == MERGED for repo in repos):
        run_epc(["sync"], state.folder, AGAIN)
        state, repos = examine_workspace(held, host)
    closed = state.adoption is not None and close_adoption(state.adoption, close_reason(adoption_close(
        state.adoption, repos, joining=answers.adopted)), host.session)
    if closed:
        print(f"closed the adoption issue {state.adoption.url} as {closed}", flush=True)
        state, repos = examine_workspace(held, host)
    out = found_lines(state, repos) + elsewhere
    out += no_check_lines(state, repos) + item_lines(state, repos, answers.adopted)
    return out + [closing(state, repos, answers, APPLY) or NOTHING]


def end_workspace(held, host, name):
    """The lines of --end name in a workspace."""
    state, repos = examine_workspace(held, host)
    if state.unread is not None:
        raise Failure(f"--end {name}: adoption issue {state.unread}; rerun {end_command(name)} once GitHub answers")
    return end_adoption(state, repos, host, name)


# --- the adoption -------------------------------------------------------------------------------


def no_check_item(name):
    """The text of deliver's no-check item on name's PR."""
    return NO_CHECK_ITEM.format(name=name)


def no_check_lines(state, repos):
    """The no-check item of each adoption repo whose task, committed or landed, holds no check: the
    agent raises it once the repo's draft PR opens."""
    names = state.adoption.adopting if state.adoption is not None else []
    out = []
    for repo in repos:
        if repo.name not in names or not repo.local or repo.stage not in (TASK, LANDED):
            continue
        ref = f"refs/heads/{repo.task_branch if repo.stage == TASK else FEATURE}"
        if "check" not in config_at(repo, ref):
            out.append(f"{repo.name}: no check; on its draft PR, raise: {no_check_item(repo.name)}")
    return out


def ordered(names, order):
    """names by their place in order, those order lacks last."""
    return sorted(dict.fromkeys(names), key=lambda name: order.index(name) if name in order else len(order))


def adoption_body(text, number, names, order):
    """text, the body of the adoption issue number, adopting names too: each on its Repos line, in
    order; a Planned task line <name>#<number>.<k> for each lacking one."""
    repos, tasks = parsed(text)
    lines, newline = body.lines_of(text)
    line = f"- Repos: {', '.join(ordered(repos + names, order))}"
    at = next((index for index in body.unfenced(lines) if REPOS_LINE.fullmatch(lines[index])), None)
    if at is None:
        lines[0:0] = [line, ""]
    else:
        lines[at] = line
    text = newline.join(lines)
    for name in names:
        if name not in tasks:
            text = tracking.put(text, following_task(text, number, name), tracking.PLANNED, "Planned",
                                title=f"Adopt {name}")
    return text


def open_adoption(state, adopting, session):
    """The Adoption of the open adoption issue, adopting those too: the issue opened in the first
    of those repos where none is open, of the Feature issue type where the host offers it."""
    names = [repo.name for repo in adopting]
    order = list(state.workspace.repos)
    adoption = state.adoption
    if adoption is None:
        name = provider.provider(adopting[0].url)[1]
        skeleton = f"- Repos: {', '.join(names)}\n\n## {body.NEEDS_ATTENTION}\n\n## {tracking.TASKS}\n"
        with writing(f"the adoption issue of {name}", f"turn on Issues in {name}'s settings"):
            issue = session.create_issue(name, ISSUE_TITLE, skeleton, ISSUE_TYPE)
        print(f"opened the adoption issue {web_url(issue)}", flush=True)
    else:
        issue = adoption.issue
    with writing(f"the Repos and Tasks of the adoption issue {web_url(issue)}"):
        wrote = session.edit_body(issue.repo, issue.number, lambda text: adoption_body(text, issue.number, names, order))
    if wrote:
        print(f"adoption issue {web_url(issue)}: adopting {', '.join(names)}", flush=True)
    adoption = Adoption.of(session.details(issue.repo, issue.number))
    for repo in adopting:
        repo.task = adoption.tasks[repo.name][0]
    return adoption


def holds(repo, ref):
    """Whether ref of repo's primary checkout holds epicycle.json."""
    return workspace.read_git("cat-file", "-e", f"{ref}:{layout.CONFIG}", cwd=repo.primary) is not None


def config_at(repo, ref):
    """The epicycle.json ref of repo's primary checkout holds, parsed; {} for none."""
    text = workspace.read_git("show", f"{ref}:{layout.CONFIG}", cwd=repo.primary)
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def committed(repo):
    """(check, checkout setup) of the epicycle.json on repo's task branch; None for each it lacks."""
    data = config_at(repo, f"refs/heads/{repo.task_branch}")
    check, checkout = data.get("check"), data.get("checkout")
    check = check.get("commit") if isinstance(check, dict) else check
    setup = checkout.get("setup") if isinstance(checkout, dict) else None
    return (check if isinstance(check, str) else None), (setup if isinstance(setup, str) else None)


def checked(repo):
    """Whether repo's check step is done: its task branch's epicycle.json holds a check, or a commit
    to it after the install's."""
    branch = f"refs/heads/{repo.task_branch}"
    if "check" in config_at(repo, branch):
        return True
    commits = workspace.read_git("rev-list", f"refs/heads/{FEATURE}..{branch}", "--", layout.CONFIG, cwd=repo.primary)
    return len((commits or "").split()) > 1


def run_shell(command, cwd):
    """Runs command in cwd, its output passed through; its exit status."""
    print(f"run: {command}  (in {cwd})", flush=True)
    return subprocess.run(command, shell=True, cwd=cwd, env=config.project_env(), stdin=subprocess.DEVNULL).returncode


def merged(data, adopt):
    """data, a parsed epicycle.json, with the adopt object merged in, each object a key deep."""
    out = dict(data)
    for key, value in adopt.items():
        held = out.get(key)
        out[key] = {**held, **value} if isinstance(held, dict) and isinstance(value, dict) else value
    return out


def set_check(repo, answers, rerun):
    """Merges repo's adopt object into the epicycle.json of its task worktree, runs the checkout
    setup there, unless skipped, and commits the file, its pre-commit hook running the check; a
    failure restores the file and stops."""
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
    if commit(path, CHECKED, rerun, layout.CONFIG, refuse=False):
        workspace.git("checkout", "HEAD", "--", layout.CONFIG, cwd=path)
        raise Stopped(HOOK_FAILED.format(name=repo.name, path=path, again=AGAIN))


def commit(path, message, rerun, *paths, refuse=True):
    """Commits paths, else every change, in the task worktree path with message, through its hooks;
    a failing commit refuses, unless refuse is false; the commit's exit status."""
    run_step(["git", "add", *(["--", *paths] if paths else ["-A"])], path, rerun, quiet=True)
    code = run_step(["git", "commit", "-q", "-m", message], path, rerun, quiet=True, refuse=refuse)
    if not code:
        print(f"committed: {message}", flush=True)
    return code


def adopt(state, repos, answers, host, rerun):
    """Runs the adoption's steps for each repo answers adopt, each step for every repo before the
    next: the issue, the feature worktrees, the task worktrees, the install and its commit, the
    checkout setup and the check, committed."""
    adopting = working(repos, answers.adopted)
    open_adoption(state, adopting, host.session)
    built = building(repos, answers.adopted)
    ws, root = state.workspace, state.folder
    missing = [repo.name for repo in built if not worktree.on_branch(ws, repo.name, FEATURE)]
    if missing:
        run_epc(["worktree", "add", FEATURE, "--repo", ",".join(missing)], root, rerun)
    for repo in built:
        if not (repo.task_worktree / ".git").exists():
            run_epc(["worktree", "add", "--task", repo.task, FEATURE], root, rerun)
    for repo in built:
        if not holds(repo, f"refs/heads/{repo.task_branch}"):
            path = repo.task_worktree
            run_epc(["install"], path, rerun)
            commit(path, INSTALLED, rerun)
    for repo in built:
        set_check(repo, answers, rerun)


def working(repos, names):
    """The repos of names whose adoption has steps left: their default branch lacks epicycle.json."""
    return [repo for repo in repos if repo.name in names and repo.stage not in (MERGED, ADOPTED)]


def unbuilt(repo, answers):
    """Whether setup's steps remain for repo: before its install's commit, or an adopt object its
    task branch lacks."""
    if repo.stage in (None, BRANCH):
        return True
    return repo.stage == TASK and bool(answers.adopting(repo.name)) and not checked(repo)


def building(repos, names):
    """The repos of names before their task's landing, where setup's steps run."""
    return [repo for repo in repos if repo.name in names and repo.stage in (None, BRANCH, TASK)]


def remote_branch(repo):
    """Whether origin of repo holds the adoption's feature branch, read once per Repo."""
    if repo.remote is None:
        repo.remote = bool(repo.local and workspace.read_git("ls-remote", "--heads", "origin", f"refs/heads/{FEATURE}",
                                                             cwd=repo.primary))
    return repo.remote


def owned(repo, pull):
    """Whether pull belongs to repo's adoption: its head commit is on the local feature branch, else,
    where none is, on origin's; --end deletes both refs."""
    if not (repo.local and pull.sha):
        return False
    ref = f"refs/heads/{FEATURE}"
    if not worktree.has_ref(repo.primary, ref):
        ref = f"refs/remotes/origin/{FEATURE}"
    return workspace.read_git("merge-base", "--is-ancestor", pull.sha, ref, cwd=repo.primary) is not None


def blocked(state, repos):
    """The repos before their task branch whose origin holds the adoption's feature branch, which no
    open adoption owns: the user deletes it before the adoption starts there. None while the adoption
    issue is unread, and none whose PRs went unread, where that branch may be a running adoption's."""
    if state.unread is not None:
        return []
    return [repo for repo in repos if repo.stage is None and repo.unread is None and remote_branch(repo)]


def awaits_github(state, repos, names):
    """Whether the adoption waits on GitHub: its issue went unread, or a repo of names with steps left."""
    return state.unread is not None or any(repo.unread for repo in working(repos, names))


def delete_item(repo, verb="delete"):
    """The user's item deleting repo's remote feature branch, opening with verb."""
    return (f"{verb} {repo.name}'s remote branch {FEATURE}: git -C {shlex.quote(str(repo.primary))} push "
            f"--no-verify origin --delete {FEATURE}")


def item_lines(state, repos, joining):
    """The action items in a workspace: the user's (a closed PR's reopening, an ended repo's remote
    branch's deletion, settings wanting admin access to read, the adoption issue's Needs attention
    items holding it open), then the agent's (settings that differ, doctor's lines no step covers);
    joining: the repos the answers adopt."""
    if state.doctor is None:
        return []
    user = [repo.filled(REOPEN_ITEM) for repo in repos if repo.stage == CLOSED]
    ended = state.adoption.ended if state.adoption is not None else []
    user += [delete_item(repo) for repo in repos if repo.name in ended and remote_branch(repo)]
    user += state.doctor.user_items() + held_items(state, repos, joining=joining)
    agent = state.doctor.settings_items() + [f"from epc doctor: {item}" for item in state.doctor.items()]
    if not (user or agent):
        return []
    return ["action items:"] + [f"  the user: {item}" for item in user] + [f"  the agent: {item}" for item in agent]


def deletion(held):
    """The user's deletion of the remote feature branch of the repos held."""
    return f"the user deletes the remote branch {FEATURE} of {', '.join(repo.name for repo in held)}"


def confirm_line(answers, held=()):
    """The line closing a plan for the user's confirmation, and the deletion of the remote branch of
    the repos held, then the --apply command."""
    then = f"they confirm and {deletion(held)}" if held else "they confirm"
    return f"{CONFIRM} {then}, run:\n{apply_command(answers)}"


def closing(state, repos, answers, mode, asked=(), held=()):
    """The line closing the output of mode, ASK, PLAN, APPLY or END, read from the live state: a refusal's
    fix; the questions asked, the adoption's repos alone taking --apply; the rerun once the user deletes
    the remote branch of the repos held; the user's confirmation of a plan with nothing yet run; the
    deliver skill's step once each adoption repo is past setup's part; the wait on the Needs attention
    items holding the adoption issue open; else the next step's command, None for a settled workspace
    with nothing left. A plan's command holds its JSON."""
    command = {ASK: ASK_COMMAND, PLAN: PLAN_COMMAND, END: "epc setup"}.get(mode, AGAIN)
    outside = state.kind != WORKSPACE
    adoption = state.adoption
    if outside and refusals(state):
        return {ASK: "Fix each refusal, then run epc setup again.",
                PLAN: "Fix each refusal, then run epc setup --plan again.",
                APPLY: f"Fix each refusal, then run {command}"}[mode]
    if asked:
        return ASK_LINE
    if held:
        if mode == PLAN and (adoption is None or joins_adoption(state, repos, answers)):
            return confirm_line(answers, held)
        return f"Next, once {deletion(held)}, run {command}"
    if outside or (mode == PLAN and (adoption is None or joins_adoption(state, repos, answers))):
        return confirm_line(answers)
    if awaits_github(state, repos, answers.adopted or ()):
        return f"Next, once GitHub answers, run {command}"
    left = working(repos, adoption.adopting) if adoption is not None else []
    if any(repo.stage in DELIVERS for repo in left) and not any(unbuilt(repo, answers) for repo in left) and not any(
            repo.stage == MERGED for repo in repos):
        return f"Next, {REVIEW_DELIVER if any(repo.stage == TASK for repo in left) else DELIVER}"
    closed = [repo.name for repo in repos if repo.stage == CLOSED]
    if closed:
        return f"Next, {reopen_waits(closed)}, run {command}"
    if state.doctor.items():
        return f"Next, act on the agent's items, then run {command}"
    if state.doctor.settings():
        return f"Next, on the user's word, {settings_step(state.doctor.settings())}"
    if state.doctor.unread():
        return f"Next, once the user acts on their items, run {command}"
    if held_items(state, repos, syncing=False, joining=answers.adopted or ()):
        return f"Next, once the adoption issue's Needs attention items are checked ({adoption.url}), run {command}"
    if settled(state, repos):
        return None
    return f"Next, run {command}"


def settings_step(names):
    """The step applying the repository settings of the repos names."""
    owners = " and ".join(f"{name}'s" for name in names)
    return f"apply {owners} repository settings: epc host setup"


def reopen_waits(names):
    """What the next step waits for while the PRs of the repos names are closed unmerged."""
    if len(names) == 1:
        return f"once the user reopens {names[0]}'s PR or asks to end {names[0]}'s adoption"
    owners = " and ".join(f"{name}'s" for name in names)
    return f"once the user reopens or asks to end each of {owners} adoption PRs"


def settled(state, repos):
    """Whether the workspace leaves setup nothing: no adoption open or unread, no pin update, no fix or
    item of doctor's, no merged repo waiting for epc sync, each repo read."""
    return (state.kind == WORKSPACE and state.adoption is None and state.unread is None and state.update is None
            and not state.doctor.pending and not any(repo.stage == MERGED or repo.unread for repo in repos))


def ended_body(text, name, tasks=()):
    """text, the adoption issue's body, its task line of name and the line of each of tasks reading
    Ended."""
    lines, newline = body.lines_of(text)
    for index in body.unfenced(lines):
        match = TASK_LINE.fullmatch(lines[index])
        if match and match[2] == name:
            lines[index] = lines[index][:match.start(3)] + ENDED
            break
    found = tracking.task_lines(lines)
    for task in tasks:
        if task in found:
            index, title, rank = found[task]
            lines[index] = tracking.render(task, title, rank, ENDED)
    return newline.join(lines)


NOT_PLANNED = "not planned"


def adoption_close(adoption, repos, ending=None, syncing=False, joining=()):
    """The adoption issue's close: (reason, the texts of its unchecked Needs attention items).

    The issue closes once every repo it holds or joining names, ending aside, is ended or adopted and
    synced; until then the result is (None, []). The reason is completed where a repo is adopted, not
    planned where none is.

    ending: the repo --end ends. syncing: a merged repo counts as synced, as after --apply's epc sync.
    joining: the repos the answers adopt."""
    names = [name for name in dict.fromkeys([*adoption.adopting, *joining]) if name != ending]
    held = [repo for repo in repos if repo.name in names]
    done = (ADOPTED, MERGED) if syncing else (ADOPTED,)
    if len(held) < len(names) or any(repo.stage not in done for repo in held):
        return None, []
    found = body.needs(body.lines_of(adoption.issue.body)[0]) or []
    return ("completed" if held else NOT_PLANNED), [text for _, checked, text in found if not checked]


def need_item(adoption, text):
    """The user's item checking the adoption issue's Needs attention item text."""
    return f"check the adoption issue's Needs attention item \"{text}\": {adoption.url}"


def held_items(state, repos, syncing=True, joining=()):
    """The user's items of the unchecked Needs attention items holding the adoption issue open."""
    if state.adoption is None:
        return []
    return [need_item(state.adoption, text)
            for text in adoption_close(state.adoption, repos, syncing=syncing, joining=joining)[1]]


def close_reason(close):
    """The reason closing the adoption issue from close, adoption_close's result: its reason where no
    item holds it open, else None."""
    reason, needs = close
    return None if needs else reason


def close_adoption(adoption, reason, session):
    """Closes the adoption issue as reason, from close_reason, and returns reason; a None reason closes
    nothing."""
    if reason is None:
        return None
    issue = adoption.issue
    with writing(f"the closing of the adoption issue {web_url(issue)} as {reason}"):
        session.close_issue(issue.repo, issue.number, reason.replace(" ", "_"))
    return reason


def end_adoption(state, repos, host, name):
    """Ends name's adoption: its open PR closes, its task line and those of its open fix tasks read
    Ended, worktree.end removes its task, fix task and feature worktrees, their peers and its local
    branches, the issue closes as adoption_close decides. Returns the output lines: the ending, the
    issue's close, the user's items (its remote branch's deletion, the Needs attention items holding
    the issue open) and the closing line."""
    adoption = state.adoption
    if adoption is None or name not in adoption.repos:
        raise Failure(f"--end {name}: no open adoption issue adopts {name}; drop --end")
    repo = next((repo for repo in repos if repo.name == name), None)
    if repo is None:
        raise Failure(f"--end {name}: the workspace holds no repo {name}; drop --end")
    if repo.stage in (MERGED, ADOPTED):
        raise Failure(f"--end {name}: {name}'s adoption PR merged; nothing to end")
    if repo.unread:
        raise Failure(f"--end {name}: {repo.unread}; run {end_command(name)}")
    issue, session = adoption.issue, host.session
    rerun = end_command(name)
    task = adoption.tasks.get(name, (None, ""))[0]
    try:
        folders = worktree.ending(state.workspace, name, FEATURE, task, rerun) if repo.local else []
    except worktree.Failure as error:
        raise Failure(str(error)) from None
    pull = repo.pull
    if pull is not None and pull.state in ("open", "draft"):
        with writing(f"the closing of {name}'s PR {web_url(pull)}"):
            session.close_pull(pull.repo, pull.number)
        print(f"closed {name}'s PR {web_url(pull)}", flush=True)
    listed = tracking.task_lines(body.lines_of(issue.body)[0])
    fixes = [held for _, held, _ in folders
             if held not in (None, task, worktree.MERGE_TASK) and held in listed]
    lines = f"{name}'s task line" + (f" and that of its fix task {fixes[0]}" if len(fixes) == 1 else
                                     f" and those of its fix tasks {', '.join(fixes)}" if fixes else "")
    with writing(f"{lines} {ENDED} on {web_url(issue)}"):
        wrote = session.edit_body(issue.repo, issue.number, lambda text: ended_body(text, name, fixes))
    if wrote:
        print(f"marked {lines} {ENDED} on {web_url(issue)}", flush=True)
    failed = worktree.end(state.workspace, name, FEATURE, folders, rerun) if repo.local else []
    if failed:
        raise Failure("; ".join(failed))
    if repo.local and worktree.has_ref(repo.primary, f"refs/remotes/origin/{FEATURE}"):
        run_step(["git", "branch", "-q", "-d", "-r", f"origin/{FEATURE}"], repo.primary, rerun, quiet=True)
    out = [f"ended {name}'s adoption; {name} stays unmanaged"]
    close = adoption_close(adoption, repos, name)
    closed = close_adoption(adoption, close_reason(close), session)
    if closed:
        out.append(f"closed the adoption issue {adoption.url} as {closed}")
    items = ([delete_item(repo)] if remote_branch(repo) else []) + [need_item(adoption, text) for text in close[1]]
    if items:
        out += ["action items:", *[f"  the user: {item}" for item in items]]
    if closed:
        return out + ["Next, run epc setup to start a new adoption" if closed == NOT_PLANNED
                      else "Next, run epc setup"]
    state.adoption = replace(adoption, tasks={**adoption.tasks, name: (task, ENDED)})
    left = [held for held in repos if held.name != name]
    rest = Answers(repos={held: {"adopt": {}} for held in adoption.adopting if held != name})
    return out + [closing(state, left, rest, END)]


# --- the command --------------------------------------------------------------------------------


def main(args, cwd=None, env=None):
    """Plain epc setup, epc setup --plan, --apply or --end; prints its lines."""
    cwd = Path(cwd or Path.cwd()).resolve()
    env = os.environ if env is None else env
    host = Host()
    missing = prerequisite_lines(host)
    if missing and (args.apply or args.end):
        raise Failure(missing[0])
    if missing:
        rerun = "epc setup --plan with the same answers" if args.plan else "epc setup"
        print("\n".join(missing + [f"Then run {rerun}."]))
        return 0
    answers = read_answers("plan" if args.plan else "apply") if args.plan or args.apply else None
    held = layout.find_workspace(cwd)
    if held is not None:
        try:
            if args.end:
                try:
                    lines = end_workspace(held, host, args.end)
                except (Refused, provider.HostError) as error:
                    raise Failure(refused_line(error, end_command(args.end))) from None
            elif args.apply:
                try:
                    lines = apply_workspace(held, answers, host)
                except (Refused, provider.HostError) as error:
                    raise Failure(refused_line(error, AGAIN)) from None
            else:
                state, repos = examine_workspace(held, host)
                if args.plan:
                    repos += url_repos(repos, answers, host)
                if not args.plan:
                    lines = ask(state, repos)
                else:
                    lines = workspace_plan_lines(state, resolved(state, answers, repos), repos)
        except layout.LayoutError as error:
            raise Failure(str(error)) from None
        print("\n".join(lines))
        return 0
    if args.end:
        raise Failure("--end goes with an adoption, in a workspace; run epc setup there")
    state = examine(cwd, answers or Answers())
    if state.kind == LINKED:
        print(f"found: {cwd}, {LINKED}")
        print(f"Run setup in its primary checkout: cd {shlex.quote(str(state.primary))} && epc setup")
        return 0
    if args.apply:
        lines = apply(state, answers, host, env)
    elif args.plan:
        repos = read_repos(state, answers, host)
        lines = plan_lines(state, resolved(state, answers, repos), repos, env)
    else:
        lines = ask(state, read_repos(state, Answers(), host))
    print("\n".join(lines))
    return 0
