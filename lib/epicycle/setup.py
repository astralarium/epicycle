"""`epc setup`: reads a folder and the code host, then prints setup's questions or its plan, or
with --apply builds the workspace.

Outside a workspace the folder's State decides both: an empty folder clones into itself; a folder
without a checkout clones into <name>, or becomes a new GitHub repo; checkouts convert in place,
or into --dir beside other files; a linked worktree points to its primary checkout. Plain setup
prints the State, then one block of numbered questions, each with its default and the flag
carrying its answer. --plan takes those flags and prints every step --apply takes, closing with
the --apply command spelling every answer, defaults included.

In a workspace, from any checkout in it, setup reads the whole workspace: each repo's adoption
offer and its progress in the adoption feature, the open adoption issue, the pinned release's
epc doctor, relayed, and the workspace's pin against the newest release. A pending review stop,
read from the issue's Reviews, is restated; a ready workspace prints its offers.

--apply re-reads the folder and runs the plan's building steps still missing: the clone; git init,
the first commit, gh repo create and the conversion in place; or the conversion; in a workspace
without repos, epc repo add. Each runs only where its flag spells it, and only with --adopt or an
open adoption issue; else --apply prints the plan and stops. A plan the live state changed beyond
progress prints anew and stops. The building closes with the step resuming this conversation in the
workspace, or a fresh session there.

In a workspace, --apply runs the plan's epc update and doctor's fixes, then the adoption's steps, each
for every repo before the next: the adoption issue, the feature worktrees, the task worktrees, the
install and its commit, the checkout setup and the check, committed, the task review stop, the
landing, the final review stop, the wait on the PRs' checks, a failed check's stop or item, and epc pr
ready; after a merge, epc sync and epc doctor. --reviewed <stop> passes the repos waiting at that stop
as the run begins, their reviewed branch unchanged since; a repo reaching it in the same run stops
there. It ends with the action items, the user's and the agent's, and the next step's command.
--end <repo> ends that repo's adoption.

Usage: epc setup [--plan <answers> | --apply <answers> [--reviewed task|final] [--end <repo>]]

Environment: those of epicycle.provider and epicycle.launcher; PATH (gh and epc); CLAUDECODE,
CLAUDE_CODE_ENTRYPOINT, CODEX_SESSION_ID and CODEX_THREAD_ID (the agent session, whose resume step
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
import tempfile
import urllib.parse
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from . import body, config, launcher, layout, provider, tracking, workspace, worktree

# The feature adopting the repos.
FEATURE = "chore/epicycle"
# The message of a new repo's first commit.
FIRST_COMMIT = "chore: start the repo"
VISIBILITIES = ("public", "private", "internal")
DEFAULT_VISIBILITY = "private"
# The dotfiles a new repo's first commit takes by default.
KEPT_DOTFILES = (".gitignore", ".gitattributes")
# The folder a folder of checkouts and other files converts into by default, inside it.
DEFAULT_DIR = "workspace"
GH_INSTALL = "https://cli.github.com"
# (text, default, flag) of the question of a folder of checkouts and other files.
DIR_QUESTION = ("The workspace's folder, which the checkouts move into", DEFAULT_DIR, "--dir <dir>")

# The States outside a workspace.
EMPTY = "a folder with no entry"
FILES = "a folder of files and no checkout"
CHECKOUTS = "a folder of checkouts and dotfiles alone"
MIXED = "a folder of checkouts and other files"
CLONE = "a lone clone"
BARE = "a bare repo"
NO_ORIGIN = "a checkout without origin"
LINKED = "a linked worktree outside a workspace"
# The States in a workspace.
WORKSPACE = "a workspace"
NO_REPOS = "a workspace without repos"

# The answers each State takes.
TAKES = {
    EMPTY: ("url", "adopt"),
    FILES: ("url", "create", "visibility", "commit", "adopt", "check", "checkout_setup"),
    CHECKOUTS: ("adopt", "check", "checkout_setup"),
    MIXED: ("dir", "adopt", "check", "checkout_setup"),
    CLONE: ("adopt", "check", "checkout_setup"),
    BARE: ("adopt", "check", "checkout_setup"),
    NO_ORIGIN: ("create", "visibility", "adopt", "check", "checkout_setup"),
    LINKED: (),
    WORKSPACE: ("adopt", "check", "checkout_setup"),
    NO_REPOS: ("url", "adopt"),
}
# The answers a URL leaves to the cloned repo.
CLONED = ("create", "visibility", "commit", "check", "checkout_setup")
# The answers spelling a building step.
BUILDING = ("url", "create", "visibility", "commit", "dir")
# The answers of the new repo, done once its origin is the repo --create names.
CREATED = ("create", "visibility", "commit")

# The adoption feature's issue.
ISSUE_TITLE = f"`{FEATURE}`: adopt the epicycle workflow"
REPOS_LINE = re.compile(r"\s*[-*+]\s+Repos:\s*(.*)")
TASK_LINE = re.compile(r"\s*[-*+]\s+\[[ xX]\]\s+(\S+)\s+Adopt\s+(\S+?):\s*(.*)")
REVIEW_LINE = re.compile(r"\s*[-*+]\s+\[([ xX])\]\s+(Task|Final) review:\s*(.*)")
ENDED = "Ended"
# The issue type of the adoption issue, where the host offers it.
ISSUE_TYPE = "Feature"
REVIEWS = "Reviews"
# The commit of the install's files, also the landed task's message; the commit of the check.
INSTALLED = "chore: adopt the epicycle workflow"
CHECKED = "chore: set the repo's check"
# --reviewed's stop -> its line under Reviews.
STOPS = {"task": "Task", "final": "Final"}

# A repo's progress in the adoption, in a workspace; None before its task branch.
BRANCH = "branch"  # its task branch, before the install's commit
TASK = "task"  # its task branch holding the install's commit, before the landing
LANDED = "landed"  # its feature branch holding epicycle.json, before its PR
DRAFT = "draft"  # its draft PR
READY = "ready"  # its PR, ready for the user's merge
CLOSED = "closed"  # its PR, closed unmerged
MERGED = "merged"  # its default branch holds epicycle.json on the host; its primary lacks it
ADOPTED = "adopted"  # its primary checkout holds epicycle.json


@dataclass(frozen=True)
class Stage:
    """What setup prints of a repo at a stage of the adoption, each text as Repo.filled takes it."""

    progress: tuple  # plain setup's state of the repo
    user: tuple = ()  # the user's action items
    agent: tuple = ()  # the agent's action items
    waits: tuple = ()  # what the next step waits for


# A closed PR's text, and the user's reopening or ending it waits for.
CLOSED_PR = "its PR {url} closed unmerged"
REOPEN = "gh pr reopen {url}, or on the user's word {end}"
# The step left of a PR ready for the merge.
MERGES = "the user merges its PR {url}"

STAGES = {
    BRANCH: Stage(("adoption under way: its task branch {branch}, before the install's commit",)),
    TASK: Stage(("adoption under way: its task branch {branch}",)),
    LANDED: Stage((f"adoption under way: its task landed on {FEATURE}, before its PR",)),
    DRAFT: Stage(("adoption under way: its draft PR {url}",)),
    READY: Stage(("adoption under way: its PR {url}, ready for the user's merge",),
                 user=("merge {name}'s PR {url}",)),
    CLOSED: Stage((f"{CLOSED_PR}; the user's item: {REOPEN}",),
                  user=("reopen {name}'s PR {url}: gh pr reopen {url}, or tell the agent to end {name}'s adoption",),
                  agent=("on the user's word, end {name}'s adoption: {end}",),
                  waits=("once the user reopens the PR or asks to end its adoption",)),
    MERGED: Stage((f"its default branch holds {layout.CONFIG}; epc sync brings it to its primary checkout",)),
}

# setup's modes: plain, --plan, --apply.
ASK, PLAN, APPLY = "ask", "plan", "apply"

# Why the adoption issue went unread with gh logged out.
LOGIN_WAIT = "waits for gh auth login"

# The text setup reads of the lines of bin/epc's doctor, each beside the line it stands for.
DOCTOR = {
    "prefix": re.compile(r"epc doctor: "),  # report: each notice, problem and the result
    "failed": re.compile(r"[0-9]+ failed"),  # report: the count of problems
    "ok": re.compile(r" ok$"),  # report: the result where none failed
    "sync": re.compile(r"epc sync"),  # unused_versions, moved_worktrees: epc sync deletes or repairs it
    "install": re.compile(r"epc install at the workspace root"),  # workspace_pin_problems, the stale harness
    "differs": re.compile(r"Settings >"),  # settings_lines: a setting differing from the kit's, its place
    "unread": re.compile(r"settings (are )?unread"),  # repo_settings, unread_lines: settings left unread
    "no check": re.compile(r"holds no check"),  # config.no_check: a repo without check.commit
}
# (command, the doctor line it fixes): the fixes --apply runs at the root.
FIXES = (("epc sync", DOCTOR["sync"]), ("epc install", DOCTOR["install"]))

# Why the user's merges come before the rest.
WHY_MERGE = (f"The rest waits for the merges: a repo counts as adopted once {layout.CONFIG} is on its default branch, "
             "where its shims, doctor's checks and the settings apply.")

# (agent, front end) -> the step resuming this conversation in the workspace folder {ws}.
RESUMES = {
    ("claude", "cli"): "exit, then `claude --continue` in {ws}",
    ("claude", "vscode"): "reload the window, then reopen this conversation from the Claude Code panel's Session history",
    ("claude", "desktop"): "reopen this conversation in the Code tab",
    ("codex", None): "exit, then `codex resume --last` in {ws}",
    (None, None): "restart your agent session in {ws} and continue this conversation",
}


class Failure(Exception):
    """A refusal with its reason; the command exits 1."""


class Refused(Exception):
    """A host read or write the host refused."""

    def __init__(self, what, error, verb, gone=None, rerun=None):
        super().__init__(what)
        self.what = what  # what went unread or unwritten
        self.error = error  # the HostError
        self.verb = verb  # "unread" or "unwritten"
        self.gone = gone  # the fix of a 410
        self.rerun = rerun  # the rerun, where it differs from the command's own


@contextlib.contextmanager
def writing(what, gone=None, rerun=None):
    """Turns a HostError of the host write inside into Refused."""
    try:
        yield
    except provider.HostError as error:
        raise Refused(what, error, "unwritten", gone, rerun) from None


@contextlib.contextmanager
def reading(what, rerun=None):
    """Turns a HostError of the host read inside into Refused."""
    try:
        yield
    except provider.HostError as error:
        raise Refused(what, error, "unread", rerun=rerun) from None


def refused_line(error, rerun):
    """The one line of a Refused or a HostError --apply met: what went unread or unwritten, a 410's
    fix, the rerun."""
    if not isinstance(error, Refused):
        return f"{error}; run {rerun}"
    fix = f"{error.gone}, then " if error.gone and error.error.status == 410 else ""
    return f"{error.what} went {error.verb}: {error.error}; {fix}run {error.rerun or rerun}"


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
    """The step resuming this conversation in the workspace folder ws."""
    return RESUMES[front_end(env)].format(ws=ws)


@dataclass
class Answers:
    """The user's answers, as their flags carry them; None for an answer not given."""

    url: str = None
    create: str = None  # <owner>/<name> of the new GitHub repo
    visibility: str = None
    commit: list = None  # the first commit's paths
    dir: str = None
    adopt: list = None  # the repos to adopt; [] for none
    check: dict = field(default_factory=dict)  # repo -> its check
    checkout_setup: dict = field(default_factory=dict)  # repo -> its checkout setup

    def given(self):
        """The names of the answers given."""
        return [found.name for found in fields(self) if getattr(self, found.name) not in (None, {})]

    def flags(self):
        """The flags spelling each answer held."""
        out = []
        for name in ("url", "create", "visibility", "dir"):
            if getattr(self, name) is not None:
                out += [f"--{name}", getattr(self, name)]
        if self.commit is not None:
            out += ["--commit", ",".join(self.commit)]
        if self.adopt is not None:
            out += ["--adopt", ",".join(self.adopt) or "none"]
        for flag, answers in (("--check", self.check), ("--checkout-setup", self.checkout_setup)):
            for repo, command in answers.items():
                out += [flag, f"{repo}={command}"]
        return out


def listed(text):
    return [part.strip() for part in text.split(",") if part.strip()]


def pairs(flag, given):
    """repo -> command of each <repo>=<command> of flag."""
    out = {}
    for item in given or ():
        repo, equals, command = item.partition("=")
        if not equals or not repo or not command:
            raise Failure(f"{flag} takes <repo>=<command>: {item}")
        out[repo] = command
    return out


def answers_of(args):
    """The Answers the parsed arguments carry."""
    if args.create is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.create):
        raise Failure(f"--create takes <owner>/<name>: {args.create}")
    adopting = None if args.adopt is None else [] if args.adopt.strip() == "none" else listed(args.adopt)
    return Answers(url=args.url, create=args.create, visibility=args.visibility,
                   commit=None if args.commit is None else listed(args.commit), dir=args.dir, adopt=adopting,
                   check=pairs("--check", args.check), checkout_setup=pairs("--checkout-setup", args.checkout_setup))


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

    def login(self):
        """The user's login; None where it reads none."""
        if self.session is None:
            return None
        try:
            return self.session.user
        except provider.HostError:
            return None

    def prerequisites(self):
        """What the user runs before --apply reaches GitHub."""
        if not self.gh:
            return [f"install gh ({GH_INSTALL}), then log in: gh auth login"]
        return [] if self.session is not None else ["log in to GitHub: gh auth login"]

    def offer(self, url):
        """(why the repo at url takes no adoption offer, why the host went unread), each None where
        none holds: off GitHub, a fork, no write access, its default branch already holding
        epicycle.json."""
        host, name = provider.provider(url or "")
        if host is None:
            return "a guest off GitHub; no adoption offer", None
        if self.session is None:
            return None, "unread on GitHub until gh auth login"
        try:
            data = self.session.repo(name)
            if host.fork(data):
                return "a guest and a fork; no adoption offer", None
            if not host.pushes(data):
                return "a guest the user cannot write to; no adoption offer", None
            branch = host.default_branch(data)
            if branch and self.session.holds(name, layout.CONFIG, branch):
                return f"adopted: its default branch {branch} holds {layout.CONFIG}", None
        except provider.HostError as error:
            if error.status == 404:
                return "a guest the user cannot read on GitHub; no adoption offer", None
            return None, f"unread on GitHub: {error}"
        return None, None

    def adoption(self, urls):
        """(the open adoption issue of a trusted author in the first of urls' GitHub repos holding one,
        why the issues went unread, as "the adoption issue <why>"); each None where none holds."""
        names = [name for host, name in map(provider.provider, (url or "" for url in urls)) if host is not None]
        if names and self.session is None:
            return None, LOGIN_WAIT
        for name in names:
            try:
                for item in self.session.open_items(name):
                    if item.kind == "issue" and item.title == ISSUE_TITLE and self.session.trusted(name, item.author):
                        return Adoption.of(item), None
            except provider.HostError as error:
                return None, f"is unread: {error}"
        return None, None

    def pull(self, url):
        """(the newest PR of the adoption feature in the GitHub repo at url, why its PRs went unread),
        each None where none holds."""
        host, name = provider.provider(url or "")
        if host is None or self.session is None:
            return None, None
        try:
            found = self.session.head_pulls(name, FEATURE)
        except provider.HostError as error:
            return None, f"its PRs are unread on GitHub: {error}"
        return (found[-1] if found else None), None


def web_url(details):
    """The page of a PR or issue on GitHub."""
    return f"https://github.com/{details.repo}/{'pull' if details.kind == 'pr' else 'issues'}/{details.number}"


def parsed(text):
    """(the Repos line's repos, repo -> (task number, status) of each task line, (stop, checked,
    repos) of each review line) of an adoption issue's body."""
    repos, tasks, reviews = [], {}, []
    lines = body.lines_of(text)[0]
    for line in (lines[index] for index in body.unfenced(lines)):
        if REPOS_LINE.fullmatch(line):
            repos = listed(REPOS_LINE.fullmatch(line)[1])
        elif TASK_LINE.fullmatch(line):
            number, repo, status = TASK_LINE.fullmatch(line).groups()
            tasks.setdefault(repo, (number, status.strip()))
        elif REVIEW_LINE.fullmatch(line):
            mark, stop, names = REVIEW_LINE.fullmatch(line).groups()
            reviews.append((stop.lower(), mark != " ", listed(names)))
    return repos, tasks, reviews


@dataclass
class Adoption:
    """The open adoption issue, as its body reads."""

    issue: object  # its provider.Details
    repos: list  # its Repos line
    tasks: dict  # repo -> (task number, status) of its line under Tasks
    reviews: list  # (stop, checked, repos) of each line under Reviews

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

    def reviewed(self, stop, repo):
        """Whether a checked line of stop under Reviews names repo."""
        return any(held == stop and ticked and repo in names for held, ticked, names in self.reviews)

    def pending(self, repos):
        """(stop, [Repo]) of the review --apply stops at, each repo adopting there that no checked
        line of it names; None where it stops at none: the task review once no repo adopting lacks
        its installed task branch, the final review once each has its PR."""
        adopting = working(repos, self.adopting)
        for stop, at, before in (("task", TASK, (None, BRANCH)), ("final", DRAFT, (None, BRANCH, TASK, LANDED))):
            waiting = [repo for repo in adopting if repo.stage == at and not self.reviewed(stop, repo.name)]
            if waiting and not any(repo.stage in before for repo in adopting):
                return stop, waiting
        return None

    @property
    def ended(self):
        """Its Repos whose task line reads Ended."""
        return [repo for repo in self.repos if repo not in self.adopting]

    def unlanded(self, title):
        """The task of its first line under Tasks titled title, where unchecked; None without one."""
        found = tracking.task_lines(body.lines_of(self.issue.body)[0])
        return next((task for task, (_, held, rank) in found.items() if held == title and rank != tracking.DONE),
                    None)

    def next_task(self, taken=0):
        """The task number after its last under Tasks, and after taken more."""
        return following_task(self.issue.body, self.issue.number, taken)


def following_task(text, number, taken=0):
    """The task number after the last under Tasks of text, the body of the issue number, and after
    taken more."""
    held = [int(task.rpartition(".")[2]) for task in tracking.task_lines(body.lines_of(text)[0])
            if task.startswith(f"{number}.") and task.rpartition(".")[2].isdigit()]
    return f"{number}.{max(held, default=0) + 1 + taken}"


@dataclass
class Repo:
    """A repo setup reads."""

    name: str  # its name in the workspace
    url: str  # its origin; None for a repo yet to create
    local: bool  # cloned here; a repo yet to clone takes no check
    skip: str = None  # why it takes no adoption offer
    unread: str = None  # why the host went unread
    primary: Path = None  # its primary checkout, in a workspace
    stage: str = None  # its progress in the adoption, in a workspace
    pull: object = None  # its adoption PR's provider.Details
    task: str = None  # its task number in the adoption issue
    workspace: object = None  # the layout.Workspace holding it, in a workspace
    remote: bool = None  # whether its origin holds the adoption's feature branch; None until read

    @property
    def offered(self):
        return self.skip is None

    @property
    def task_branch(self):
        return f"task/{FEATURE}/{self.task}"

    @property
    def task_worktree(self):
        return layout.path(self.workspace, self.name, FEATURE, self.task)

    def filled(self, text):
        """text with {name}, {url} (its PR), {branch} (its task branch) and {end} (the command ending its
        adoption) filled in."""
        return text.format(name=self.name, url=web_url(self.pull) if self.pull else None, branch=self.task_branch,
                           end=apply_command(Answers(), end=self.name))

    def texts(self, kind):
        """The texts of kind, a field of Stage, of its stage, filled in; () at a stage without one."""
        stage = STAGES.get(self.stage)
        return tuple(self.filled(text) for text in (getattr(stage, kind) if stage else ()))

    def progress(self):
        """Its stage in the adoption, as plain setup names it; None before its task branch."""
        return next(iter(self.texts("progress")), None)

    def line(self):
        where = f" ({self.url})" if self.url else ""
        state = "; ".join(filter(None, (self.progress() or self.skip, self.unread))) or "adoptable"
        return f"{self.name}{where}: {state}"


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
    others   the folder's entries beside its checkouts, bare repos and dotfiles
    top      the folder a new repo takes its name from: the checkout's top, else folder
    unborn   a checkout without origin holding no commit, which takes the first commit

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
    unborn: bool = False
    workspace: object = None
    adoption: object = None
    unread: str = None
    doctor: object = None
    update: str = None

    @property
    def home(self):
        return self.top or self.folder

    @property
    def ready(self):
        """A workspace whose doctor passes, no adoption under way, the adoption issue read."""
        return self.kind == WORKSPACE and self.doctor.passed and self.adoption is None and self.unread is None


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


def examine(folder, answers):
    """The State of folder, outside a workspace; its plan built from answers where it converts."""
    top = layout.checkout_root(folder)
    common = workspace.bare_common(top, folder)
    if top is not None and common is None and not workspace.is_primary(top):
        primary = linked_primary(top)
        if primary is not None:
            return State(LINKED, folder, primary=primary)
    if common is not None or top is not None:
        kind = BARE if common is not None else CLONE
        name, unborn = None, False
        if kind == CLONE and not (workspace.read_git("remote", "get-url", "origin", cwd=top)):
            kind, name = NO_ORIGIN, new_name(answers, top)
            unborn = not worktree.has_ref(top, "HEAD")
        return State(kind, folder, plan=in_place_plan(folder, name), top=top, unborn=unborn)
    names = entries(folder)
    if not names:
        return State(EMPTY, folder)
    held = workspace.held_checkouts(folder)
    bares = bare_folders(folder)
    if not held and not bares:
        return State(FILES, folder, others=[name for name in names if not name.startswith(".")])
    kept = checkout_folders(folder, held + bares)
    others = [name for name in names if not name.startswith(".") and name not in kept]
    if not others:
        return State(CHECKOUTS, folder, plan=in_place_plan(folder, None))
    paths = [os.path.relpath(found, folder) for found in held]
    target = answers.dir or DEFAULT_DIR
    command = shlex.join(["epc", "convert", "--worktrees", *paths, "--dir", target])
    specs = [workspace.spec(path, url=False) for path in paths]
    plan = workspace.Plan(*workspace.joined(specs, target, folder), worktrees=True, rerun=command)
    plan.refusals = list({str(refusal): refusal for refusal in
                          [*workspace.bare_in_folder(folder), *plan.refusals]}.values())
    return State(MIXED, folder, plan=plan, convert=command, others=others)


def bare_folders(folder):
    """The folders of folder, and of its main, that are a bare repo or a checkout of one, as
    workspace.bare_in_folder reads them."""
    primary = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    held += [] if workspace.is_primary(primary) else layout.subfolders(primary, dot=False)
    return [sub for sub in held if workspace.bare_common(sub if (sub / ".git").exists() else None, sub) is not None]


def new_name(answers, folder):
    """The name of the repo setup creates: --create's, else the folder's."""
    return answers.create.split("/", 1)[1] if answers.create else folder.name


def in_place_plan(folder, name):
    """The Plan converting the checkout holding folder, or the folder of checkouts, in place, as epc
    convert --worktrees does; name names a checkout without origin, whose origin refusal the new repo
    answers."""
    root, moves, refused = workspace.in_place(folder, name)
    plan = workspace.Plan(root, None, moves, refused, in_place=True, worktrees=True, rerun="epc convert --worktrees")
    if name is not None:
        plan.refusals = [refusal for refusal in plan.refusals if not isinstance(refusal, workspace.OriginRefusal)]
    return plan


def first_commit_paths(folder):
    """The top-level entries of folder git would add to a new repo: untracked and unignored, the
    dotfiles but .gitignore and .gitattributes left out, and each entry holding a .git."""
    scratch = Path(tempfile.mkdtemp(prefix="epicycle-setup."))
    try:
        env = config.project_env()
        subprocess.run(["git", "init", "-q", "--bare", str(scratch)], check=True, capture_output=True, env=env)
        run = subprocess.run(["git", f"--git-dir={scratch}", f"--work-tree={folder}", "ls-files", "-z", "--others",
                              "--exclude-standard", "--directory"], cwd=folder, capture_output=True, text=True, env=env)
        if run.returncode != 0:
            raise Failure(f"git ls-files: {run.stderr.strip()}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    found = dict.fromkeys(path.split("/", 1)[0] for path in run.stdout.split("\0") if path)
    return [name for name in found if (not name.startswith(".") or name in KEPT_DOTFILES)
            and not (folder / name / ".git").exists()]


# --- the workspace ------------------------------------------------------------------------------


@dataclass
class Doctor:
    """The pinned release's epc doctor of the workspace, its lines less the epc doctor: prefix."""

    problems: list
    notices: list
    guests: list = field(default_factory=list)  # the guests' primary folders, which adoption gives a check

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
        """Whether line names a guest's missing check, which its adoption's --check answers."""
        return line.split(":", 1)[0] in self.guests and bool(DOCTOR["no check"].search(line))

    def items(self):
        """The lines no fix covers, settings lines and guests' missing checks aside, each the agent's
        item."""
        return [line for line in self.problems + self.notices
                if not self.fixed(line) and not self.on_settings(line) and not self.adopts(line)]

    @staticmethod
    def on_settings(line):
        """Whether line names a repo's settings on the host, which epc host setup applies: the user's."""
        return bool(DOCTOR["differs"].search(line) or DOCTOR["unread"].search(line))

    def settings(self):
        """The repos (by the folder doctor names) whose settings on the host differ from the kit's."""
        return list(dict.fromkeys(line.split(":", 1)[0] for line in self.notices if DOCTOR["differs"].search(line)))

    @property
    def pending(self):
        """Whether a fix or an item waits."""
        return bool(self.fixes() or self.items())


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
    state = State(WORKSPACE if held.repos else NO_REPOS, Path(root), workspace=held, adoption=adoption,
                  unread=unread, doctor=run_doctor(held), update=update)
    repos = [workspace_repo(state, name, origins[name], host) for name in held.repos]
    state.doctor.guests = [os.path.relpath(repo.primary, state.folder) for repo in repos if repo.stage != ADOPTED]
    return state, repos


def workspace_repo(state, name, url, host):
    """The Repo of name in the workspace, with its adoption offer and its progress."""
    primary = layout.path(state.workspace, name)
    local = (primary / ".git").exists()
    if local and (primary / layout.CONFIG).is_file():
        rel = os.path.relpath(primary, state.folder)
        return Repo(name, url, local, f"adopted: {rel} holds {layout.CONFIG}", primary=primary, stage=ADOPTED,
                    workspace=state.workspace)
    skip, unread = host.offer(url)
    repo = Repo(name, url, local, skip, unread, primary=primary, workspace=state.workspace)
    adoption = state.adoption
    if skip and skip.startswith("adopted"):
        repo.stage = MERGED
    if adoption is None or name not in adoption.adopting:
        if repo.offered and repo.stage is None and remote_branch(repo):
            read_pull(repo, host)
        return repo
    repo.task = adoption.tasks.get(name, (None, ""))[0]
    read_pull(repo, host)
    if repo.pull is not None and repo.pull.state == "closed" and not owned(repo, repo.pull):
        repo.pull = None
    if repo.pull is not None:
        repo.stage = {"merged": MERGED, "closed": CLOSED, "draft": DRAFT}.get(repo.pull.state, READY)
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
    """The Repos of the workspace state builds: the clone of --url, the new repo, or each checkout
    the plan converts, each with its adoption offer."""
    if state.kind in (EMPTY, FILES, NO_REPOS) and answers.url:
        name = workspace.repo_name(answers.url)
        skip, unread = host.offer(answers.url)
        return [Repo(name, answers.url, False, skip, unread)]
    if state.kind == FILES or state.kind == NO_ORIGIN:
        return [Repo(new_name(answers, state.home), None, True)]
    if state.plan is None:
        return []
    out = []
    for move in state.plan.moves:
        url = state.plan.remotes.get(move.name, {}).get("origin")
        skip, unread = host.offer(url)
        out.append(Repo(move.name, url, True, skip, unread))
    return out


def workspace_root(state, answers):
    """The folder of the workspace the plan builds; None where it is unknown."""
    if state.kind in (EMPTY, WORKSPACE, NO_REPOS):
        return state.folder
    if state.kind == FILES and answers.url:
        return state.folder / workspace.repo_name(answers.url)
    if state.kind == FILES:
        return state.folder
    return state.plan.root if state.plan is not None else None


def refusals(state, answers):
    """The convert refusals standing, and the clone's."""
    out = list(state.plan.refusals) if state.plan is not None else []
    if state.kind == FILES and answers.url:
        target = workspace_root(state, answers)
        if (target.exists() or target.is_symlink()) and layout.find_workspace(target) != target:
            out.append(workspace.Refusal(f"{target} exists", "move it aside, then run epc setup again",
                                         user=True))
    return out


def refusal_lines(found):
    return [f"refused: {refusal} (the {'user' if refusal.user else 'agent'}'s fix)" for refusal in found]


# --- the questions ------------------------------------------------------------------------------


def candidates(repos):
    """The repos adoption may take: each offered."""
    return [repo for repo in repos if repo.offered]


def default_adopt(state, repos):
    """The names --adopt defaults to: the open adoption's repos, else every repo offered."""
    offered = [repo.name for repo in candidates(repos)]
    if state.adoption is not None:
        return [name for name in state.adoption.adopting if name in offered + progressed(state, repos)]
    return offered


def outside_adoption(state, repos):
    """The repos offered that the open adoption leaves out, Ended ones aside: each the adopt question
    offers to join it."""
    return [repo for repo in candidates(repos) if repo.name not in state.adoption.repos and repo.stage is None]


def joining(state, repos, answers):
    """Whether answers adopt a repo outside the open adoption, which nothing ran for yet."""
    names = {repo.name for repo in outside_adoption(state, repos)}
    return any(name in names for name in answers.adopt or ())


def progressed(state, repos):
    """The repos whose default branch holds epicycle.json: an adoption's progress, with no step left."""
    return [repo.name for repo in repos if repo.stage in (MERGED, ADOPTED)]


def questions(state, repos, login):
    """(text, default, flag) of each question state calls for."""
    out = []
    name = state.home.name
    if state.kind == EMPTY:
        out.append(("The URL of the repo to clone into this folder", "none; required", "--url <url>"))
    if state.kind == NO_REPOS:
        out.append(("The URL of the repo to add to this workspace", "none; required", "--url <url>"))
    if state.kind == FILES:
        out.append(("The URL of the repo to clone into a new folder here; none makes this folder a new repo",
                    "none", "--url <url>"))
    if state.kind in (FILES, NO_ORIGIN):
        out.append(("The new GitHub repo" + (" (for no --url)" if state.kind == FILES else ""),
                    f"{login or '<login>'}/{name}", "--create <owner>/<name>"))
        out.append(("Its visibility", DEFAULT_VISIBILITY, f"--visibility {'|'.join(VISIBILITIES)}"))
    if state.kind == FILES or state.unborn:
        out.append(("The paths of its first commit",
                    ",".join(first_commit_paths(state.home)) or "none; required", "--commit <path>,..."))
    if state.kind == MIXED:
        out.append(DIR_QUESTION)
    offered = candidates(repos) if state.adoption is None else outside_adoption(state, repos)
    default = ",".join(default_adopt(state, repos)) or "none"
    unread = [repo.name for repo in offered if repo.unread]
    if state.adoption is not None:
        if offered:
            out.append((f"The repos to adopt the epicycle workflow in: the adoption's {default.replace(',', ', ')}, "
                        f"and those of {', '.join(repo.name for repo in offered)} to join it", default,
                        "--adopt <repo>,..."))
    elif state.kind in (EMPTY, NO_REPOS):
        verb = "cloned" if state.kind == EMPTY else "added"
        out.append((f"Adopt the epicycle workflow in the {verb} repo, where setup finds it adoptable",
                    f"the {verb} repo where adoptable", "--adopt <repo>|none"))
    elif unread:
        out.append((f"The repos to adopt the epicycle workflow in once gh is logged in; setup reads "
                    f"{', '.join(unread)} as guests", default, "--adopt <repo>,...|none"))
    elif state.kind == FILES:
        out.append(("Adopt the epicycle workflow in the new repo, or with --url in the cloned repo where setup "
                    "finds it adoptable", f"{name}, or with --url the cloned repo where adoptable",
                    "--adopt <repo>,...|none"))
    elif offered:
        out.append(("The repos to adopt the epicycle workflow in", default, "--adopt <repo>,...|none"))
    if state.adoption is not None:
        offered = [repo for repo in candidates(repos) if repo in offered or (
            repo.name in state.adoption.adopting and repo.stage in (None, BRANCH))]
    for repo in offered:
        if not repo.local or repo.stage not in (None, BRANCH, TASK):
            continue
        out.append((f"{repo.name}'s check, where adopted: a command run from its root on every commit; propose one "
                    "from the repo's CI, scripts and docs", "none", f"--check {repo.name}=<command>"))
        out.append((f"{repo.name}'s checkout setup, where adopted: a command run in each new checkout; propose one "
                    "from the repo's docs", "none", f"--checkout-setup {repo.name}=<command>"))
    return out


def found_lines(state, repos):
    """The state as found."""
    out = [f"found: {state.folder}, {state.kind}"]
    if state.others and state.kind == MIXED:
        out.append(f"  other entries: {', '.join(state.others)}")
    out += [f"  {repo.line()}" for repo in repos if repo.url]
    return out


def on_github(state, answers, repos):
    """Whether the plan reaches GitHub: a new repo there, a repo to clone or add whose URL is unknown
    or there, or a repo whose origin is there."""
    if state.kind == NO_ORIGIN or (state.kind == FILES and not answers.url):
        return True
    if state.kind in (EMPTY, NO_REPOS) and answers.url is None:
        return True
    return any(provider.provider(repo.url or "")[0] is not None for repo in repos)


def ask(state, repos, host, answers):
    """The lines of plain setup: the state, then the questions as one block."""
    out = found_lines(state, repos)
    found = refusals(state, answers)
    if found:
        return out + refusal_lines(found) + [closing(state, repos, answers, host, ASK)]
    asked = questions(state, repos, host.login())
    line = closing(state, repos, answers, host, ASK, asked)
    prerequisites = host.prerequisites() if on_github(state, answers, repos) else []
    return out + question_lines(asked, prerequisites, True) + [line]


def question_lines(asked, prerequisites, block):
    """The questions as one numbered block, the prerequisites opening it; with block, "none" stands
    for no question."""
    if not (asked or prerequisites or block):
        return []
    out = ["Questions:"] + [f"  Before --apply, the user runs: {step}" for step in prerequisites]
    out += [f"  {number}. {text}. Default: {default}. Flag: {flag}" for number, (text, default, flag) in
            enumerate(asked, 1)]
    return out + ([] if asked else ["  none"])


# --- the plan -----------------------------------------------------------------------------------


def takes_of(state):
    """The answers the state takes."""
    return TAKES[state.kind] + (("commit",) if state.unborn else ())


def unasked(state, answers):
    """The answers given that the state asks no question for."""
    takes = takes_of(state)
    if answers.url:
        takes = [name for name in takes if name not in CLONED]
    return [name for name in answers.given() if name not in takes]


def flag_names(names):
    return ", ".join("--" + name.replace("_", "-") for name in names)


def refuse_unasked(state, answers):
    """Refuses each answer the state asks no question for."""
    found = unasked(state, answers)
    if found:
        flags = flag_names(found)
        raise Failure(f"{state.folder} is {state.kind}{' to clone into' if answers.url else ''}, which takes no "
                      f"{flags}; drop it, as epc setup's questions show")


def resolved(state, answers, repos, host):
    """answers with each default filled in; refuses an answer naming a repo that takes none."""
    out = replace(answers)
    if state.kind == EMPTY and not out.url:
        raise Failure(f"{state.folder} is {EMPTY}; name the repo to clone: --url <url>")
    takes = takes_of(state)
    new = state.kind == NO_ORIGIN or (state.kind == FILES and not out.url)
    if new:
        login = host.login()
        if out.create is None and login is None:
            raise Failure("the new repo's owner is unread; log in to GitHub, gh auth login, or name it: "
                          "--create <owner>/<name>")
        out.create = out.create or f"{login}/{state.home.name}"
        out.visibility = out.visibility or DEFAULT_VISIBILITY
    if (state.kind == FILES and new) or state.unborn:
        out.commit = out.commit if out.commit is not None else first_commit_paths(state.home)
        if not out.commit:
            raise Failure(f"{state.home} holds no path for the first commit; name them: --commit <path>,...")
    if "dir" in takes:
        out.dir = out.dir or DEFAULT_DIR
    if state.kind == NO_REPOS and not out.url:
        raise Failure(f"{state.folder} is {NO_REPOS}; name the repo to add: --url <url>")
    offered = {repo.name: repo for repo in candidates(repos)}
    if out.adopt is None:
        out.adopt = default_adopt(state, repos)
    named = {repo.name: repo for repo in repos}
    for name in out.adopt:
        if name not in named:
            raise Failure(f"--adopt {name}: no such repo here; name one of {', '.join(named) or 'none'}")
        if name not in offered and name not in progressed(state, repos):
            raise Failure(f"--adopt {name}: {named[name].skip}; drop it")
    left = [name for name in state.adoption.adopting if name in offered and name not in out.adopt] if (
        state.adoption is not None) else []
    if left:
        raise Failure(f"--adopt leaves out {', '.join(left)} of the open adoption {state.adoption.url}: name "
                      f"{'it' if len(left) == 1 else 'them'}, or on the user's word end a repo's adoption: epc setup "
                      "--apply --end <repo>")
    for flag, given in (("--check", out.check), ("--checkout-setup", out.checkout_setup)):
        for name in given:
            if name not in out.adopt:
                raise Failure(f"{flag} {name}=…: {name} is no repo to adopt here; adopt it, or drop the {flag}")
            if not named[name].local:
                raise Failure(f"{flag} {name}=…: {name} is yet to clone and takes none now; deliver's no-check item "
                              "sets it later")
    return out


def restart(env, root, folder, command):
    """The step after the building: resuming this conversation in the workspace root where the
    session's folder is root, else a fresh session there; each naming command."""
    if root == folder:
        return (f"restart the session in the workspace: {resume_step(env, root)}; then say: continue setup. "
                f"A fresh session at {root} runs instead: {command}")
    return f"open a new agent session at {root} and run: {command}"


def adopt_step(repos, issue, rest):
    """The plan's step adopting repos in the feature, issue and rest after the feature's name; it
    waits for those unread on GitHub."""
    unread = [repo.name for repo in repos if repo.unread]
    waits = f", once setup reads {', '.join(unread)} on GitHub" if unread else ""
    return f"adopt {', '.join(repo.name for repo in repos)} in the feature {FEATURE}{issue}{waits}{rest}"


def plan_lines(state, answers, repos, host, env):
    """Every step --apply takes, then the closing line; the refusals in its place where any
    stands."""
    root = workspace_root(state, answers)
    out = found_lines(state, repos)
    if on_github(state, answers, repos):
        out += [f"before --apply, the user runs: {step}" for step in host.prerequisites()]
    out.append("the plan:")
    steps = []
    if state.kind == EMPTY:
        steps.append(f"clone {answers.url} to {root / layout.PRIMARY / repos[0].name}; {root} becomes the "
                     "workspace: epc clone " + shlex.join([answers.url, "--dir", "."]))
    elif state.kind == FILES and answers.url:
        steps.append(f"clone {answers.url} to {root / layout.PRIMARY / repos[0].name}; {root} becomes the "
                     "workspace: epc clone " + shlex.quote(answers.url))
    if state.kind == FILES and not answers.url:
        steps.append(f"start a repo in {state.folder}: git init")
    if (state.kind == FILES and not answers.url) or (state.kind == NO_ORIGIN and answers.commit):
        steps.append(f"commit {', '.join(answers.commit)}: git add -- {shlex.join(answers.commit)} && git commit -m "
                     f"{shlex.quote(FIRST_COMMIT)}")
    if state.kind in (FILES, NO_ORIGIN) and not answers.url:
        source = "." if state.home == state.folder else shlex.quote(str(state.home))
        steps.append(f"create the {answers.visibility} GitHub repo {answers.create} and push to it: gh repo create "
                     f"{answers.create} --source {source} --push --{answers.visibility}")
    if state.kind == FILES and not answers.url:
        name = repos[0].name
        steps += ["convert in place: epc convert --worktrees", f"{root} becomes the workspace",
                  f"move {root} to {root / layout.PRIMARY / name}", f"list {name} in {root / layout.CONFIG}",
                  "pin the workspace at the newest release"]
    if state.plan is not None:
        steps.append(f"convert{' in place' if state.kind != MIXED else ''}: {state.convert}")
        steps += state.plan.lines(refusals=False)
        if state.kind == NO_ORIGIN:
            steps.append(f"list {repos[0].name} in {root / layout.CONFIG}, its origin the new repo")
    line = closing(state, repos, answers, host, PLAN)
    found = refusals(state, answers)
    if found:
        return out + [f"  {step}" for step in steps] + refusal_lines(found) + [line]
    steps.append(restart(env, root, state.folder, apply_command(answers)))
    adopted = [repo for repo in repos if repo.name in answers.adopt]
    if adopted:
        steps.append(adopt_step(adopted, "", f": its issue in {adopted[0].name}, a task per repo running epc install "
                                "and the repo's check, the task review, the landing opening each repo's draft PR, the "
                                "final review, and each PR marked ready"))
        for repo in adopted:
            check = answers.check.get(repo.name)
            setup = answers.checkout_setup.get(repo.name)
            steps.append(f"{repo.name}: " + (f"check {check}" if check else
                                             "no check; its PR takes deliver's no-check item")
                         + (f"; checkout setup {setup}" if setup else ""))
    else:
        steps.append("adopt no repo")
    return out + [f"  {step}" for step in steps] + [line]


# --- in a workspace -----------------------------------------------------------------------------


def workspace_found_lines(state, repos):
    """The workspace as found: its repos, the adoption and doctor's lines."""
    out = [f"found: {state.folder}, {state.kind}"]
    out += [f"  {repo.line()}" for repo in repos]
    if state.adoption is not None:
        out.append(f"  the adoption: its issue {state.adoption.url} is open, adopting "
                   f"{', '.join(state.adoption.adopting) or 'none'}")
    elif state.unread:
        out.append(f"  the adoption: its issue {state.unread}")
    doctor = state.doctor
    out += [f"  epc doctor: {line}" for line in doctor.problems]
    out += [f"  epc doctor: {line}" for line in doctor.notices if doctor.fixed(line) or line in doctor.items()]
    if doctor.passed:
        out.append("  epc doctor: passes")
    return out


def review_lines(state, stop, repos):
    """The pending review restated."""
    names = ", ".join(repo.name for repo in repos)
    if stop == "task":
        branches = ", ".join(f"{repo.name} {repo.task_branch} in "
                             f"{repo.task_worktree}" for repo in repos)
        work = f"run a worker-tier reviewer on each repo's task branch: {branches}"
    else:
        work = (f"run deliver's Final review of the feature {FEATURE} across its PRs: "
                + ", ".join(web_url(repo.pull) for repo in repos))
    return [f"pending: the {STOPS[stop].lower()} review of {names}, its line under Reviews of {state.adoption.url}",
            f"  {work}"]


def ask_workspace(state, repos, host, answers):
    """The lines of plain setup in a workspace: the state, then a pending stop restated, or the
    questions as one block, a ready workspace's offers ahead of them."""
    out = workspace_found_lines(state, repos)
    stop = state.adoption.pending(repos) if state.adoption is not None else None
    asked = questions(state, repos, host.login()) if stop is None else []
    line = closing(state, repos, answers, host, ASK, asked)
    if stop is not None:
        out += review_lines(state, *stop)
    else:
        if state.ready:
            out += ready_lines(state, repos, "through the questions below" if asked else None)
        prerequisites = host.prerequisites() if on_github(state, answers, repos) else []
        out += question_lines(asked, prerequisites, not state.ready and state.adoption is None)
    return out + ([line] if line else [])


def ready_lines(state, repos, adopting="through epc setup's questions"):
    """The ready workspace and its offers: epc host setup for each repo whose settings differ, and
    adopting the guests offered, as adopting names; None makes no adoption offer."""
    out = ["ready: epc doctor passes and no adoption is under way; " + (
        "doctor's fixes and items wait, which epc setup --plan lists" if state.doctor.pending else "nothing to do")]
    offers = [f"  the user runs epc host setup to apply the kit's settings to {folder}, whose settings differ"
              for folder in state.doctor.settings()]
    if adopting and any(repo.offered and repo.stage is None for repo in repos):
        offers.append(f"  adopting the epicycle workflow, {adopting}")
    return out + (["offers, made on each run:", *offers] if offers else [])


def remaining(state, repo, answers):
    """The adoption steps repo has left, in order."""
    if repo.stage == READY:
        return [repo.filled(MERGES)]
    if repo.stage == CLOSED:
        return [repo.filled(f"{CLOSED_PR}: the user's {REOPEN}")]
    adoption = state.adoption
    reviewed = (lambda stop: adoption is not None and adoption.reviewed(stop, repo.name))
    branch = (workspace.default_branch(repo.primary) if repo.local else None) or "its default branch"
    steps = []
    if repo.stage is None:
        steps.append("add its task worktree, run epc install there and commit its files")
    if repo.stage == BRANCH:
        steps.append(f"run epc install in its task worktree {repo.task_worktree} "
                     "and commit its files")
    if repo.stage in (None, BRANCH, TASK):
        if repo.stage == TASK and checked(repo):
            check, setup = committed(repo)
        else:
            check, setup = answers.check.get(repo.name), answers.checkout_setup.get(repo.name)
        steps.append((f"checkout setup {setup}, then " if setup else "")
                     + (f"check {check}, committed in {layout.CONFIG}" if check
                        else "no check; its PR takes deliver's no-check item"))
        if not reviewed("task"):
            steps.append("the task review")
        steps.append(f"land the task: epc worktree squash, opening its draft PR into {branch}")
    if repo.stage == LANDED:
        steps.append(f"push {FEATURE} and open its draft PR into {branch}")
    if not reviewed("final"):
        steps.append("the final review")
    pull = repo.pull.reference if repo.stage in (DRAFT, READY, CLOSED) else "<n>"
    steps.append(f"wait on its checks: epc watch --pr {pull}")
    steps += ["mark it ready: epc pr ready", "the user merges it"]
    return steps


def workspace_plan_lines(state, answers, repos, host, confirm=False):
    """Every step --apply takes in the workspace, then the closing line: the user's confirmation
    where nothing of the adoption ran yet, or confirm asks it; else the next step's command."""
    root = state.folder
    out = workspace_found_lines(state, repos)
    if on_github(state, answers, repos):
        out += [f"before --apply, the user runs: {step}" for step in host.prerequisites()]
    out.append("the plan:")
    adopted = [repo for repo in repos if repo.name in answers.adopt]
    adopting = working(repos, answers.adopt)
    held = blocked(state, adopting)
    steps = [f"the user's item, before every step: {delete_item(repo, repo.pull)}" for repo in held]
    if state.update:
        steps.append(f"update the workspace's pin {state.workspace.version} to {state.update}, at {root}: epc update")
    if state.kind == NO_REPOS:
        steps.append(f"add {answers.url} to the workspace at {root / layout.PRIMARY / repos[0].name}: epc repo add "
                     + shlex.quote(answers.url))
    steps += [f"doctor's fix, at {root}: {fix}" for fix in state.doctor.fixes()]
    steps += [f"the agent's item from epc doctor: {item}" for item in state.doctor.items()]
    if state.unread:
        steps.append(f"the adoption issue {state.unread}" + (
            ": setup reads it then, resuming an adoption under way" if state.unread == LOGIN_WAIT
            else "; run epc setup --plan again once GitHub answers"))
    steps += [f"{repo.name}: {repo.progress()}" for repo in repos if repo.stage == MERGED]
    if adopting:
        issue = (f"its issue {state.adoption.url}" if state.adoption is not None
                 else f"opening its issue {ISSUE_TITLE} in {adopting[0].name}")
        steps.append(adopt_step(adopting, f", {issue}", "; each step runs for every repo before the next"))
        steps += [f"{repo.name}: " + "; ".join(remaining(state, repo, answers)) for repo in adopting]
    steps += [f"{repo.name}: {repo.skip}; no step remains" for repo in adopted if repo.stage == ADOPTED]
    if not adopted:
        steps.append("adopt no repo")
    steps += [f"skip {repo.name}: {repo.skip}" for repo in repos
              if repo.skip and repo.stage not in (ADOPTED, MERGED)]
    line = confirm_line(answers, held) if confirm else closing(state, repos, answers, host, PLAN, held=held)
    return out + [f"  {step}" for step in steps] + [line]


# --- the building -----------------------------------------------------------------------------


def dropped(answers, names):
    """answers less those named."""
    return replace(answers, **{name: {} if name in ("check", "checkout_setup") else None for name in names})


def less(answers, names, kinds=("adopt", "check", "checkout_setup")):
    """answers less the repos names, in the answers of kinds."""
    out = {kind: {name: held for name, held in getattr(answers, kind).items() if name not in names}
           for kind in kinds if kind != "adopt"}
    if "adopt" in kinds and answers.adopt is not None:
        out["adopt"] = [name for name in answers.adopt if name not in names]
    return replace(answers, **out)


def apply_command(answers, reviewed=None, end=None):
    return shlex.join(["epc", "setup", "--apply", *answers.flags(), *(["--reviewed", reviewed] if reviewed else []),
                       *(["--end", end] if end else [])])


def sentence(text):
    return text[:1].upper() + text[1:]


def epc_argv():
    """The epc running each step: PATH's, which runs the release the workspace pins and the newest
    outside one, else this tree's."""
    found = shutil.which("epc")
    return [found] if found else [sys.executable, str(Path(__file__).resolve().parents[2] / launcher.COMMAND)]


def run_step(argv, cwd, rerun, shown=None):
    """Runs a building step in cwd, its output passed through; a failure refuses, naming rerun."""
    shown = shown or shlex.join(argv)
    print(f"run: {shown}", flush=True)
    ran = subprocess.run(argv, cwd=cwd, env=config.project_env(), stdin=subprocess.DEVNULL)
    if ran.returncode != 0:
        raise Failure(f"{shown} exited {ran.returncode}; fix what it names, then run {rerun}")


def run_epc(args, cwd, rerun, check=True):
    """Runs epc with args in cwd; with check, a failure refuses, naming rerun."""
    shown = shlex.join(["epc", *args])
    if check:
        return run_step([*epc_argv(), *args], cwd, rerun, shown)
    print(f"run: {shown}", flush=True)
    subprocess.run([*epc_argv(), *args], cwd=cwd, env=config.project_env(), stdin=subprocess.DEVNULL)


def made_origin(state, given):
    """Whether the lone clone's origin is the GitHub repo --create names."""
    origin = workspace.read_git("remote", "get-url", "origin", cwd=state.home) or ""
    name = provider.provider(origin)[1]
    return given.create is not None and name is not None and name.lower() == given.create.lower()


def done(state, given):
    """The building answers whose step the folder shows done: the first commit of a checkout without
    origin holding one, the new repo of a lone clone whose origin it is."""
    if state.kind == NO_ORIGIN and not state.unborn:
        return ("commit",)
    if state.kind == CLONE and made_origin(state, given):
        return CREATED
    return ()


def build(state, answers, rerun):
    """Runs the plan's building steps: the clone; or git init, the first commit, gh repo create and
    the conversion in place; or the conversion."""
    folder = state.folder
    if state.kind == EMPTY:
        return run_epc(["clone", answers.url, "--dir", "."], folder, rerun)
    if state.kind == FILES and answers.url:
        return run_epc(["clone", answers.url], folder, rerun)
    if state.kind == FILES:
        run_step(["git", "init", "-q"], folder, rerun)
    if state.kind == FILES or (state.kind == NO_ORIGIN and answers.commit):
        run_step(["git", "add", "--", *answers.commit], state.home, rerun)
        run_step(["git", "commit", "-q", "-m", FIRST_COMMIT], state.home, rerun)
    if state.kind in (FILES, NO_ORIGIN):
        source = "." if state.home == folder else str(state.home)
        run_step(["gh", "repo", "create", answers.create, "--source", source, "--push", f"--{answers.visibility}"],
                 folder, rerun)
    if state.kind == MIXED:
        return run_epc(shlex.split(state.convert)[1:], folder, rerun)
    os.chdir(state.home.parent)  # setup's own folder moves with the checkout
    return run_epc(["convert", "--worktrees"], state.home, rerun)


def missing_flag(state, given):
    """Whether the command leaves out a flag spelling one of the state's building steps."""
    if state.kind == FILES and not given.url:
        return given.create is None or given.commit is None
    if state.kind == NO_ORIGIN:
        return given.create is None or (given.commit is None and state.unborn)
    return state.kind == MIXED and given.dir is None


def dir_question(state, answers):
    """The --dir question of a folder of checkouts and other files, pointing to --plan."""
    command = shlex.join(["epc", "setup", "--plan", *answers.flags()])
    return question_lines([DIR_QUESTION], [], False) + [
        f"Ask the user the question, then run {command} --dir <dir> and show the user its plan."]


def apply(state, given, host, env):
    """The lines of --apply outside a workspace, building it where the command spells each step."""
    folder = state.folder
    built = folder / given.dir if given.dir else workspace_root(state, given) if state.kind == FILES and given.url \
        else None
    if built is not None and layout.find_workspace(built) == built.resolve():
        return [f"found: {built.resolve()}, the workspace built",
                sentence(restart(env, built.resolve(), folder, apply_command(given)))]
    if state.kind == CLONE and any(name in given.given() for name in CREATED) and not made_origin(state, given):
        refuse_unasked(state, given)
    answers = dropped(given, done(state, given))
    changed = unasked(state, answers)
    answers = dropped(answers, changed)
    repos = read_repos(state, answers, host)
    if changed:
        return [f"the plan changed: {folder} is now {state.kind}, which takes no {flag_names(changed)}",
                *plan_lines(state, resolved(state, answers, repos, host), repos, host, env)]
    full = resolved(state, answers, repos, host)
    adoption = host.adoption([repo.url for repo in repos])[0] if answers.adopt is None else None
    if (answers.adopt is None and adoption is None) or missing_flag(state, answers):
        plan = plan_lines(state, full, repos, host, env)
        return plan[:-1] + dir_question(state, answers) if state.kind == MIXED and answers.dir is None else plan
    found = refusals(state, full)
    if found:
        return found_lines(state, repos) + refusal_lines(found) + [closing(state, repos, full, host, APPLY)]
    build(state, full, apply_command(full))
    root = workspace_root(state, full)
    return [f"built the workspace {root}", sentence(restart(env, root, folder, apply_command(full)))]


def changed_adoption(state, repos, answers):
    """(the lines naming each repo the adopt set names that is now unadoptable or Ended, answers
    without them); no lines where none is."""
    named = answers.adopt if answers.adopt is not None else state.adoption.adopting
    by_name = {repo.name: repo for repo in repos}
    kept, out, gone = progressed(state, repos), [], []
    for name in named:
        repo = by_name.get(name)
        if state.adoption is not None and name in state.adoption.repos and name not in state.adoption.adopting:
            out.append(f"the plan changed: {name}'s adoption is {ENDED}")
        elif repo is not None and not repo.offered and name not in kept:
            out.append(f"the plan changed: {name} is now {repo.skip}")
        else:
            continue
        gone.append(name)
    return out, less(replace(answers, adopt=named), gone)


def apply_workspace(held, given, host, reviewed=None, end=None):
    """The lines of --apply in a workspace: epc repo add where it holds no repos; then, with --adopt
    or an open adoption issue, the plan's epc update, doctor's fixes and the adoption's steps, stopping
    at each review; then the action items. With end, ends that repo's adoption alone."""
    state, repos = examine_workspace(held, host)
    answers = dropped(given, [name for name in BUILDING if not (name == "url" and state.kind == NO_REPOS)])
    refuse_unasked(state, answers)
    passing = passed(state, repos, reviewed)
    if end is not None:
        if state.unread is not None:
            raise Failure(f"--end {end}: the adoption issue {state.unread}; run it again then")
        return end_adoption(state, repos, answers, host, end)
    if state.kind == NO_REPOS:
        repos = read_repos(state, answers, host)
        full = resolved(state, answers, repos, host)
        if answers.adopt is None and state.adoption is None:
            return workspace_plan_lines(state, full, repos, host)
        run_epc(["repo", "add", answers.url], state.folder, apply_command(full))
        state, repos = examine_workspace(held, host)
        answers = dropped(answers, ["url"])
    if answers.adopt is None and state.adoption is None:
        return workspace_plan_lines(state, resolved(state, answers, repos, host), repos, host)
    changes, answers = changed_adoption(state, repos, answers)
    if changes:
        return changes + workspace_plan_lines(state, resolved(state, answers, repos, host), repos, host, confirm=True)
    full = resolved(state, answers, repos, host)
    deleting = blocked(state, [repo for repo in repos if repo.name in full.adopt])
    if deleting:
        names = ", ".join(repo.name for repo in deleting)
        before = "the adoption's issue" if state.adoption is None else f"{names}'s first step"
        return workspace_found_lines(state, repos) + [
            f"stopped before {before}: the origin of {names} holds {FEATURE}, which no open adoption owns",
            "action items:",
            *[f"  the user: {delete_item(repo, repo.pull)}" for repo in deleting],
            closing(state, repos, full, host, APPLY, held=deleting)]
    rerun = apply_command(full)
    if state.update:
        run_epc(["update"], state.folder, rerun)
        state, repos = examine_workspace(held, host)
    fixes = state.doctor.fixes()
    for fix in fixes:
        run_epc(shlex.split(fix)[1:], state.folder, rerun)
    if fixes:
        state, repos = examine_workspace(held, host)
    if not awaits_github(state, repos, full.adopt) and working(repos, full.adopt):
        waiting = adopt(state, repos, full, host, passing, rerun)
        state, repos = examine_workspace(held, host)
        if waiting:
            stop = ("task", [repo for repo in repos if repo.name in waiting])
            return workspace_found_lines(state, repos) + review_lines(state, *stop) + [
                closing(state, repos, full, host, APPLY)]
    return finish(held, state, repos, full, host, passing, rerun)


def passed(state, repos, reviewed):
    """(stop, name -> the head of its reviewed branch) of the repos --reviewed passes: those waiting
    at its stop as the run begins."""
    stop = state.adoption.pending(repos) if reviewed and state.adoption is not None else None
    if stop is None or stop[0] != reviewed:
        return None, {}
    return reviewed, {repo.name: reviewed_head(repo, reviewed) for repo in stop[1]}


def reviewed_head(repo, stop):
    """The head of the branch stop's review reads in repo: its task branch, or its feature branch."""
    branch = repo.task_branch if stop == "task" else FEATURE
    return workspace.read_git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=repo.primary)


# --- the adoption -------------------------------------------------------------------------------


def no_check_item(name):
    """The text of deliver's no-check item on name's PR."""
    return (f"Propose {name}'s check: a check.commit in its {layout.CONFIG}, run from its root on every commit, "
            f"which a fix task of {FEATURE} commits")


def ordered(names, order):
    """names by their place in order, those order lacks last."""
    return sorted(dict.fromkeys(names), key=lambda name: order.index(name) if name in order else len(order))


def adoption_body(text, number, names, order):
    """text, the body of the adoption issue number, adopting names too: each on its Repos line, in
    order; a Planned task line <number>.<k> for each lacking one; a Task review and a Final review
    line of those no line of that review names."""
    repos, tasks, reviews = parsed(text)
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
            text = tracking.put(text, following_task(text, number), tracking.PLANNED, "Planned", title=f"Adopt {name}")
    added = []
    for stop in ("Task", "Final"):
        missing = [name for name in names
                   if not any(held == stop.lower() and name in named for held, _, named in reviews)]
        if missing:
            added.append(f"- [ ] {stop} review: {', '.join(missing)}")
    if not added:
        return text
    lines, newline = body.lines_of(text)
    span = body.section(lines, REVIEWS)
    if span is None:
        kept = body.trimmed(lines)
        return newline.join(kept + ["", f"## {REVIEWS}", "", *added, ""])
    last = max(index for index in range(span[0], span[1]) if index == span[0] or lines[index].strip())
    lines[last + 1:last + 1] = ["", *added] if last == span[0] else added
    return newline.join(lines)


def open_adoption(state, adopting, session):
    """The Adoption of the open adoption issue, adopting those too: the issue opened in the first
    of those repos where none is open, of the Feature issue type where the host offers it."""
    names = [repo.name for repo in adopting]
    order = list(state.workspace.repos)
    adoption = state.adoption
    if adoption is None:
        name = provider.provider(adopting[0].url)[1]
        skeleton = (f"- Repos: {', '.join(names)}\n\n## {body.NEEDS_ATTENTION}\n\n## {tracking.TASKS}\n\n"
                    f"## {REVIEWS}\n")
        with writing(f"the adoption issue of {name}", f"turn on Issues in {name}'s settings"):
            issue = session.create_issue(name, ISSUE_TITLE, skeleton, ISSUE_TYPE)
        print(f"opened the adoption issue {web_url(issue)}", flush=True)
    else:
        issue = adoption.issue
    with writing(f"the Repos and Tasks of the adoption issue {web_url(issue)}"):
        wrote = session.edit_body(issue.repo, issue.number, lambda text: adoption_body(text, issue.number, names, order))
    if wrote:
        print(f"the adoption issue {web_url(issue)} adopts {', '.join(names)}", flush=True)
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
    """Runs command in cwd, its output passed through; whether it passed."""
    print(f"run: {command}  (in {cwd})", flush=True)
    return subprocess.run(command, shell=True, cwd=cwd, env=config.project_env(), stdin=subprocess.DEVNULL).returncode == 0


def set_check(state, repo, answers, rerun):
    """Writes repo's --check and --checkout-setup answers into the epicycle.json of its task
    worktree, runs the checkout setup, then the check, there, and commits them; a failure restores
    the file and refuses, naming the task worktree and the primary checkout."""
    command, setup = answers.check.get(repo.name), answers.checkout_setup.get(repo.name)
    if not (command or setup) or checked(repo):
        return
    path = repo.task_worktree
    data = json.loads((path / layout.CONFIG).read_text(encoding="utf-8"))
    if command:
        data["check"] = command
    if setup:
        data.setdefault("checkout", {})["setup"] = setup
    (path / layout.CONFIG).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    for kind, field_name, given in (("checkout setup", "checkout_setup", setup), ("check", "check", command)):
        if given and not run_shell(given, path):
            workspace.git("checkout", "--", layout.CONFIG, cwd=path)
            without = less(answers, [repo.name], [field_name])
            default = workspace.default_branch(repo.primary) or "its default branch"
            raise Failure(f"{repo.name}'s {kind} `{given}` failed in its task worktree {path}: fix the repo's files or "
                          f"{layout.CONFIG} there, commit, then run {rerun}; where it fails on {default} in its "
                          f"primary checkout {repo.primary} too, drop the {kind}: {apply_command(without)}")
    # The commit's pre-commit hook runs the check once more, as every commit does.
    run_step(["git", "add", "--", layout.CONFIG], path, rerun)
    run_step(["git", "commit", "-q", "-m", CHECKED], path, rerun)


def review_stop(adoption, stop, at, passing, session, answers):
    """The names of the repos of at waiting on stop's review: those whose line stays unchecked, after
    checking the lines of those passing (passed's result) whose reviewed branch kept its head. A
    refused check names the rerun with --reviewed where it covers every repo unreviewed."""
    heads = passing[1] if passing[0] == stop else {}
    unreviewed = [repo for repo in at if not adoption.reviewed(stop, repo.name)]
    names = {repo.name for repo in unreviewed if repo.name in heads and heads[repo.name] == reviewed_head(repo, stop)}
    ticked = [repo for repo in unreviewed if repo.name in names]
    if ticked:
        tick(adoption, stop, ticked, session, apply_command(answers, stop if len(ticked) == len(unreviewed) else None))
    return [repo.name for repo in unreviewed if repo.name not in names]


def tick(adoption, stop, repos, session, rerun):
    """Checks each unchecked line of stop under the adoption issue's Reviews naming one of repos; a
    refused write names rerun."""
    names, issue = {repo.name for repo in repos}, adoption.issue

    def edit(text):
        lines, newline = body.lines_of(text)
        for index in reversed(body.unfenced(lines)):
            match = REVIEW_LINE.fullmatch(lines[index])
            if not (match and match[1] == " " and match[2] == STOPS[stop]):
                continue
            held = listed(match[3])
            ticked, rest = [name for name in held if name in names], [name for name in held if name not in names]
            if ticked:
                lines[index:index + 1] = [f"- [x] {STOPS[stop]} review: {', '.join(ticked)}"] + (
                    [f"- [ ] {STOPS[stop]} review: {', '.join(rest)}"] if rest else [])
        return newline.join(lines)

    with writing(f"the check of the {stop} review of {', '.join(sorted(names))} on {web_url(issue)}", rerun=rerun):
        wrote = session.edit_body(issue.repo, issue.number, edit)
    if wrote:
        print(f"checked the {stop} review of {', '.join(repo.name for repo in repos)} on {web_url(issue)}", flush=True)


def raise_no_check(state, repos, host, rerun):
    """Raises deliver's no-check item on the open PR of each of repos whose feature branch's
    epicycle.json holds no check, where its Needs attention holds none of the item's text."""
    for repo in repos:
        if not repo.local or "check" in config_at(repo, f"refs/heads/{FEATURE}"):
            continue
        pull = host.pull(repo.url)[0]
        if pull is None or pull.state not in ("open", "draft"):
            continue
        raise_item(state, pull, no_check_item(repo.name), host, rerun)


def raise_item(state, pull, text, host, rerun):
    """Raises text on pull with epc pr needs, where its Needs attention holds none of it, checked or
    not; whether it raised it."""
    with reading(web_url(pull), rerun):
        held = host.session.details(pull.repo, pull.number).body
    if any(text in found for found in set().union(*body.boxes(held))):
        return False
    run_epc(["pr", "needs", web_url(pull), text], state.folder, rerun)
    return True


def adopt(state, repos, answers, host, passing, rerun):
    """Runs the adoption's steps up to the landing for each repo answers adopt, each step for every
    repo before the next: the issue, the feature worktrees, the task worktrees, the install and its
    commit, the checkout setup and the check, the task review stop, which passes the repos passing,
    and the landing of the rest. The names of the repos waiting on the task review."""
    adopting = working(repos, answers.adopt)
    adoption = open_adoption(state, adopting, host.session)
    building = [repo for repo in adopting if repo.stage in (None, BRANCH, TASK)]
    waiting = land(state, adoption, building, host, passing, answers, rerun) if building else []
    for repo in adopting:
        if repo.stage == LANDED:
            open_landed(state, repo, rerun)
    raise_no_check(state, adopting, host, rerun)
    return waiting


def working(repos, names):
    """The repos of names whose adoption has steps left: their default branch lacks epicycle.json."""
    return [repo for repo in repos if repo.name in names and repo.stage not in (MERGED, ADOPTED)]


def open_landed(state, repo, rerun):
    """Pushes repo's feature branch, whose task landed, and opens its draft PR, checking its task
    line, as the squash does."""
    run_step(["git", "push", "-q", "-u", "origin", FEATURE], repo.primary, rerun)
    head = workspace.git("rev-parse", f"refs/heads/{FEATURE}", cwd=repo.primary)
    tracking.land(config.load_workspace(state.folder), repo.name, FEATURE, repo.task, head,
                  tracking.summary(INSTALLED))


def land(state, adoption, building, host, passing, answers, rerun):
    """Runs the steps of the repos building from the feature worktrees to the landing, landing each
    the task review passed; the names of those waiting on it."""
    ws, root = state.workspace, state.folder
    missing = [repo.name for repo in building if not worktree.on_branch(ws, repo.name, FEATURE)]
    if missing:
        run_epc(["worktree", "add", FEATURE, "--repo", ",".join(missing)], root, rerun)
    for repo in building:
        if not (repo.task_worktree / ".git").exists():
            run_epc(["worktree", "add", "--task", repo.task, FEATURE, "--repo", repo.name], root, rerun)
    for repo in building:
        if not holds(repo, f"refs/heads/{repo.task_branch}"):
            path = repo.task_worktree
            run_epc(["install"], path, rerun)
            run_step(["git", "add", "-A"], path, rerun)
            run_step(["git", "commit", "-q", "-m", INSTALLED], path, rerun)
    for repo in building:
        set_check(state, repo, answers, rerun)
    waiting = review_stop(adoption, "task", building, passing, host.session, answers)
    for repo in building:
        if repo.name not in waiting:
            run_epc(["worktree", "squash", repo.task, FEATURE, "-m", INSTALLED], root, rerun)
    return waiting


# --- after the landing --------------------------------------------------------------------------


def base_failing_item(name, base):
    """The text of the item on a PR whose check name fails on its base branch too."""
    return f"The check {name} fails on {base} too: fix it there; the PR stays a draft until it passes"


def unchecked(repo):
    """The unchecked items under Needs attention of repo's open PR."""
    return sorted(body.boxes(repo.pull.body)[0]) if repo.stage in (DRAFT, READY) else []


def refs(repos):
    return " ".join(repo.pull.reference for repo in repos)


def check_state(session, repo):
    """(verdict, the failed checks, those failing on its base branch too) of repo's PR: pending,
    failed or passed."""
    pull = session.pull(repo.pull.repo, repo.pull.number)
    checks = session.checks(pull.repo, pull)
    failed = sorted({run.name for run in checks.runs if run.result in provider.FAILED})
    if checks.verdict != "failed":
        return checks.verdict, failed, []
    try:
        base = session.commit_checks(pull.repo, urllib.parse.quote(pull.base, safe=""))
    except provider.HostError:
        base = ()
    broken = {run.name for run in base if run.result in provider.FAILED}
    return "failed", failed, [name for name in failed if name in broken]


def finish(held, state, repos, answers, host, passing, rerun):
    """Runs the adoption's steps after the landing: epc sync and epc doctor after a merge; the final
    review stop, which passes the repos passing; the wait on pending checks; a failed check's stop,
    or its item where the base branch fails it too; epc pr ready. The lines closing the run."""
    if any(repo.stage == MERGED for repo in repos):
        run_epc(["sync"], state.folder, rerun)
        run_epc(["doctor"], state.folder, rerun, check=False)
        state, repos = examine_workspace(held, host)
    adoption, pending, fixes = state.adoption, [], []
    adopting = working(repos, answers.adopt)
    drafts = [repo for repo in adopting if repo.stage == DRAFT]
    if adoption is not None and drafts and all(repo.stage in (DRAFT, READY, CLOSED) for repo in adopting):
        unreviewed = review_stop(adoption, "final", drafts, passing, host.session, answers)
        ticked = any(not adoption.reviewed("final", repo.name) and repo.name not in unreviewed for repo in drafts)
        if unreviewed:
            if ticked:
                state, repos = examine_workspace(held, host)
            stop = ("final", [repo for repo in repos if repo.name in unreviewed])
            return workspace_found_lines(state, repos) + review_lines(state, *stop) + [
                closing(state, repos, answers, host, APPLY)]
        green, changed = [], ticked
        for repo in drafts:
            with reading(f"the checks of {web_url(repo.pull)}", rerun):
                verdict, failed, broken = check_state(host.session, repo)
            if verdict == "pending":
                pending.append(repo)
            elif verdict == "passed":
                green.append(repo)
            elif len(broken) < len(failed):
                fixes.append((repo, [name for name in failed if name not in broken]))
            else:
                for name in broken:
                    changed |= raise_item(state, repo.pull, base_failing_item(name, repo.pull.base), host, rerun)
        if not pending and not fixes:
            for repo in green:
                if not unchecked(repo):
                    run_epc(["pr", "ready", web_url(repo.pull)], state.folder, rerun)
                    changed = True
        if changed:
            state, repos = examine_workspace(held, host)
    out = workspace_found_lines(state, repos) + fix_lines(state, fixes)
    if pending:
        out.append(f"waiting: the checks of {', '.join(web_url(repo.pull) for repo in pending)} are pending")
    if state.ready:
        out += ready_lines(state, repos)
    command = apply_command(answers)
    out += item_lines(state, repos, answers, host, command)
    line = closing(state, repos, answers, host, APPLY, waiting=pending, fixes=fixes)
    return out + ([line] if line else [])


def fix_lines(state, fixes):
    """The stop at each repo's failed checks: the fix task of the feature, within the adoption's
    files."""
    out, taken = [], 0
    for repo, names in fixes:
        title = f"Fix {repo.name}'s checks"
        task = state.adoption.unlanded(title)
        if task is None:
            task, taken = state.adoption.next_task(taken), taken + 1
        path = layout.path(state.workspace, repo.name, FEATURE, task)
        add = ["epc", "worktree", "add", "--task", task, FEATURE, "--repo", repo.name, "--title", title]
        squash = ["epc", "worktree", "squash", task, FEATURE, "-m", f"chore: fix {repo.name}'s checks"]
        steps = ([] if (path / ".git").exists() else [shlex.join(add)]) + [f"commit the fix in {path}",
                                                                          shlex.join(squash)]
        out += [f"stopped: the checks {', '.join(names)} of {repo.name}'s PR {web_url(repo.pull)} failed",
                f"  fix them in the fix task {task} of {FEATURE}, within the adoption's files, which git diff "
                f"--name-only origin/{repo.pull.base}...{FEATURE} lists in {repo.primary}:",
                f"  {'; '.join(steps)}"]
    return out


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


def delete_item(repo, pull):
    """The user's item deleting repo's remote feature branch, which closes pull where it is open."""
    closes = f", which closes its PR {web_url(pull)}" if pull is not None and pull.state in ("open", "draft") else ""
    return (f"delete {repo.name}'s remote branch {FEATURE}{closes}: git -C {shlex.quote(str(repo.primary))} push "
            f"--no-verify origin --delete {FEATURE}")


def item_lines(state, repos, answers, host, command):
    """The action items: the user's, then the agent's, then why the rest waits for the merges."""
    user, agent = [], []
    if on_github(state, answers, repos):
        user += [f"{step}, then the agent reruns {command}" for step in host.prerequisites()]
    opened = [repo for repo in repos if repo.stage in (DRAFT, READY)]
    for repo in repos:
        user += repo.texts("user")
        user += [f"answer the item on {repo.name}'s PR {web_url(repo.pull)}: {text}" for text in unchecked(repo)]
    ended = state.adoption.ended if state.adoption is not None else []
    user += [delete_item(repo, repo.pull) for repo in repos if repo.name in ended and remote_branch(repo)]
    if not state.ready:
        user += [f"apply the kit's settings to {folder}, whose settings differ: epc host setup"
                 for folder in state.doctor.settings()]
    if opened:
        agent.append(f"arm epc watch --pr {refs(opened)}")
    if any(unchecked(repo) for repo in opened):
        agent.append(f"act on each item the user answers, then epc pr needs <item> --done <text>, then rerun {command} "
                     "to mark the PR ready")
    agent += [text for repo in repos for text in repo.texts("agent")]
    agent += [f"from epc doctor: {item}" for item in state.doctor.items()]
    unmerged = [repo for repo in repos if repo.stage in (DRAFT, READY, CLOSED)]
    if unmerged:
        agent.append(f"after the merges, run {command}: it runs epc sync and epc doctor, and offers epc host setup "
                     "where the settings differ")
    if not (user or agent):
        return []
    return (["action items:"] + [f"  the user: {item}" for item in user] + [f"  the agent: {item}" for item in agent]
            + ([WHY_MERGE] if unmerged else []))


def deletion(held):
    """The user's deletion of the remote feature branch of the repos held."""
    return f"the user deletes the remote branch {FEATURE} of {', '.join(repo.name for repo in held)}"


def confirm_line(answers, held=()):
    """The line closing a plan for the user's confirmation, and the deletion of the remote branch of
    the repos held."""
    then = f"they confirm and {deletion(held)}" if held else "they confirm"
    return f"Show the user this plan; once {then}, run {apply_command(answers)}"


def closing(state, repos, answers, host, mode, asked=(), waiting=(), fixes=(), held=()):
    """The line closing the output of mode, ASK, PLAN or APPLY, read from the live state: a refusal's
    fix; the questions asked, the adoption's repos alone taking --apply; the rerun once the user deletes
    the remote branch of the repos held; the user's confirmation of a plan with nothing yet run; else
    the next step's command, None for a ready workspace with nothing left."""
    command = apply_command(answers)
    outside = state.kind not in (WORKSPACE, NO_REPOS)
    adoption = state.adoption
    if outside and refusals(state, answers):
        return {ASK: "Fix each refusal, then run epc setup again.",
                PLAN: "Fix each refusal, then run epc setup --plan again.",
                APPLY: f"Fix each refusal, then run {command}"}[mode]
    if asked:
        then = "--apply" if adoption is not None and not outside_adoption(state, repos) else "--plan"
        return f"Ask the user all of them in one message, then run epc setup {then} <flags>."
    if held:
        if mode == PLAN and (adoption is None or joining(state, repos, answers)):
            return confirm_line(answers, held)
        return f"Next, once {deletion(held)}, run {command}"
    if mode == ASK and (outside or adoption is None):
        return None if state.ready and not state.doctor.pending else "Run epc setup --plan."
    if outside or (mode == PLAN and (adoption is None or joining(state, repos, answers))):
        return confirm_line(answers)
    if on_github(state, answers, repos) and host.prerequisites():
        return f"Next, once the user logged in to GitHub with gh auth login, run {command}"
    if awaits_github(state, repos, answers.adopt or ()):
        return f"Next, once GitHub answers, run {command}"
    stop = adoption.pending(repos) if adoption is not None else None
    if stop is not None:
        return f"Next, once the {stop[0]} review's findings are settled, run {apply_command(answers, stop[0])}"
    if fixes:
        return f"Next, fix the failed checks in the fix tasks above, then run {command}"
    if waiting:
        return f"Next, run epc watch --pr {refs(waiting)}; once the checks finish, run {command}"
    opened = [repo for repo in repos if repo.stage in (DRAFT, READY)]
    if opened:
        return (f"Next, run epc watch --pr {refs(opened)}; once the user answers an item or merges a PR, run "
                    f"{command}")
    waits = next((text for repo in repos for text in repo.texts("waits")), None)
    if waits:
        return f"Next, {waits}, run {command}"
    if state.doctor.items():
        return f"Next, act on the agent's items, then run {command}"
    if state.ready:
        return None
    return f"Next, run {command}"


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


def end_adoption(state, repos, answers, host, name):
    """Ends name's adoption: its task line and those of its open fix tasks read Ended, worktree.end
    removes its task, fix task and feature worktrees, their peers and its local branches, the issue
    closes as not planned where name was its last repo. The lines naming the deletion of its remote
    branch and the continuing command."""
    adoption = state.adoption
    if adoption is None or name not in adoption.repos:
        raise Failure(f"--end {name}: no open adoption issue adopts {name}; drop --end")
    repo = next((repo for repo in repos if repo.name == name), None)
    if repo is None:
        raise Failure(f"--end {name}: the workspace holds no repo {name}; drop --end")
    rest = less(answers, [name])
    command, issue, session = apply_command(rest), adoption.issue, host.session
    rerun = apply_command(answers, end=name)
    task = adoption.tasks.get(name, (None, ""))[0]
    try:
        folders = worktree.ending(state.workspace, name, FEATURE, task, rerun) if repo.local else []
    except worktree.Failure as error:
        raise Failure(str(error)) from None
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
        run_step(["git", "branch", "-q", "-d", "-r", f"origin/{FEATURE}"], repo.primary, rerun)
    out = [f"ended {name}'s adoption; {name} stays a guest"]
    left = [held for held in adoption.adopting if held != name]
    if not left:
        with writing(f"the closing of the adoption issue {web_url(issue)} as not planned"):
            session.close_issue(issue.repo, issue.number, "not_planned")
        out.append(f"closed the adoption issue {web_url(issue)} as not planned")
    if remote_branch(repo):
        out += ["action items:", f"  the user: {delete_item(repo, repo.pull)}"]
    return out + [f"Next, run {command}" if left else "Next, epc setup asks the questions of a new adoption"]


# --- the command --------------------------------------------------------------------------------


def main(args, cwd=None, env=None):
    """Plain epc setup, epc setup --plan or epc setup --apply; prints its lines."""
    cwd = Path(cwd or Path.cwd()).resolve()
    env = os.environ if env is None else env
    answers = answers_of(args)
    if (args.reviewed or args.end) and not args.apply:
        raise Failure("--reviewed and --end go with --apply")
    if answers.given() and not (args.plan or args.apply):
        raise Failure("answers go with --plan: epc setup --plan <flags>")
    held = layout.find_workspace(cwd)
    if held is not None:
        host = Host()
        try:
            if args.apply:
                try:
                    lines = apply_workspace(held, answers, host, args.reviewed, args.end)
                except (Refused, provider.HostError) as error:
                    raise Failure(refused_line(error, apply_command(answers, end=args.end))) from None
            else:
                state, repos = examine_workspace(held, host)
                if args.plan:
                    refuse_unasked(state, answers)
                repos = read_repos(state, answers, host) if state.kind == NO_REPOS else repos
                if not args.plan:
                    lines = ask_workspace(state, repos, host, answers)
                else:
                    lines = workspace_plan_lines(state, resolved(state, answers, repos, host), repos, host)
        except layout.LayoutError as error:
            raise Failure(str(error)) from None
        print("\n".join(lines))
        return 0
    if args.reviewed or args.end:
        raise Failure(f"--{'reviewed' if args.reviewed else 'end'} goes with an adoption, in a workspace; run epc setup "
                      "there")
    state = examine(cwd, answers)
    if state.kind == LINKED:
        print(f"found: {cwd}, {LINKED}")
        print(f"Run setup in its primary checkout: cd {shlex.quote(str(state.primary))} && epc setup")
        return 0
    host = Host()
    if args.apply:
        lines = apply(state, answers, host, env)
    elif args.plan:
        refuse_unasked(state, answers)
        repos = read_repos(state, answers, host)
        lines = plan_lines(state, resolved(state, answers, repos, host), repos, host, env)
    else:
        lines = ask(state, read_repos(state, answers, host), host, answers)
    print("\n".join(lines))
    return 0
