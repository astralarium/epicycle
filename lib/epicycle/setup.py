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
workspace, or a fresh session there. Past the building, --apply prints the workspace's plan.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import body, config, launcher, layout, provider, workspace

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

# A convert refusal whose fix is the user's: it moves, renames or finishes the user's work, or
# takes a value only the user knows.
USER_FIX = re.compile(r"by hand|finish or abort|move it|rename|bring it back|deinit|<[a-z]")

# The adoption feature's issue.
ISSUE_TITLE = f"`{FEATURE}`: adopt the epicycle workflow"
REPOS_LINE = re.compile(r"\s*[-*+]\s+Repos:\s*(.*)")
TASK_LINE = re.compile(r"\s*[-*+]\s+\[[ xX]\]\s+(\S+)\s+Adopt\s+(\S+?):\s*(.*)")
REVIEW_LINE = re.compile(r"\s*[-*+]\s+\[([ xX])\]\s+(Task|Final) review:\s*(.*)")
ENDED = "Ended"
# --reviewed's stop -> its line under Reviews.
STOPS = {"task": "Task", "final": "Final"}

# A repo's progress in the adoption, in a workspace; None before its task branch.
BRANCH = "branch"  # its task branch, before the install's commit
TASK = "task"  # its task branch holding the install's commit, before the landing
DRAFT = "draft"  # its draft PR
READY = "ready"  # its PR, ready for the user's merge
CLOSED = "closed"  # its PR, closed unmerged
MERGED = "merged"  # its default branch holds epicycle.json on the host; its primary lacks it
ADOPTED = "adopted"  # its primary checkout holds epicycle.json

# Why the adoption issue went unread with gh logged out.
LOGIN_WAIT = "waits for gh auth login"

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
        return [name for name in ("url", "create", "visibility", "commit", "dir", "adopt", "check", "checkout_setup")
                if getattr(self, name) not in (None, {})]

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
    adopt = None if args.adopt is None else [] if args.adopt.strip() == "none" else listed(args.adopt)
    return Answers(url=args.url, create=args.create, visibility=args.visibility,
                   commit=None if args.commit is None else listed(args.commit), dir=args.dir, adopt=adopt,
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
        """The newest PR of the adoption feature in the GitHub repo at url; None without one."""
        host, name = provider.provider(url or "")
        if host is None or self.session is None:
            return None
        try:
            found = self.session.head_pulls(name, FEATURE)
        except provider.HostError:
            return None
        return found[-1] if found else None


def web_url(details):
    """The page of a PR or issue on GitHub."""
    return f"https://github.com/{details.repo}/{'pull' if details.kind == 'pr' else 'issues'}/{details.number}"


@dataclass
class Adoption:
    """The open adoption issue, as its body reads."""

    issue: object  # its provider.Details
    repos: list  # its Repos line
    tasks: dict  # repo -> (task number, status) of its line under Tasks
    reviews: list  # (stop, checked, repos) of each line under Reviews

    @classmethod
    def of(cls, issue):
        repos, tasks, reviews = [], {}, []
        lines = body.lines_of(issue.body)[0]
        for line in (lines[index] for index in body.unfenced(lines)):
            if REPOS_LINE.fullmatch(line):
                repos = listed(REPOS_LINE.fullmatch(line)[1])
            elif TASK_LINE.fullmatch(line):
                number, repo, status = TASK_LINE.fullmatch(line).groups()
                tasks[repo] = (number, status.strip())
            elif REVIEW_LINE.fullmatch(line):
                mark, stop, names = REVIEW_LINE.fullmatch(line).groups()
                reviews.append((stop.lower(), mark != " ", listed(names)))
        return cls(issue, repos, tasks, reviews)

    @property
    def url(self):
        return web_url(self.issue)

    @property
    def adopting(self):
        """Its Repos less those Ended."""
        return [repo for repo in self.repos if not self.tasks.get(repo, ("", ""))[1].startswith(ENDED)]

    def reviewed(self, stop, repo):
        """Whether a checked line of stop under Reviews names repo."""
        return any(held == stop and checked and repo in names for held, checked, names in self.reviews)

    def pending(self, repos):
        """(stop, [Repo]) of the first unchecked review whose repos all stand at it; None where none
        does: the task review at their installed task branches, the final review at their draft PRs."""
        by_name = {repo.name: repo for repo in repos}
        for stop, checked, names in self.reviews:
            at = TASK if stop == "task" else DRAFT
            if not checked and names and all(name in by_name and by_name[name].stage == at for name in names):
                return stop, [by_name[name] for name in names]
        return None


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

    @property
    def offered(self):
        return self.skip is None

    @property
    def task_branch(self):
        return f"task/{FEATURE}/{self.task}"

    def progress(self):
        """Its stage in the adoption, as plain setup names it; None before its task branch."""
        url = web_url(self.pull) if self.pull else None
        return {BRANCH: f"adoption under way: its task branch {self.task_branch}, before the install's commit",
                TASK: f"adoption under way: its task branch {self.task_branch}",
                DRAFT: f"adoption under way: its draft PR {url}",
                READY: f"adoption under way: its PR {url}, ready for the user's merge",
                CLOSED: f"its PR {url} closed unmerged; the user's item: gh pr reopen {url}, or on the user's word "
                        f"epc setup --apply --end {self.name}",
                MERGED: f"its default branch holds {layout.CONFIG}; epc sync brings it to its primary checkout",
                }.get(self.stage)

    def line(self):
        where = f" ({self.url})" if self.url else ""
        state = self.progress() or self.skip or self.unread or "adoptable"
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
            unborn = workspace.read_git("rev-parse", "--verify", "-q", "HEAD", cwd=top) is None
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
    main = folder / layout.PRIMARY
    held = layout.subfolders(folder, dot=False)
    held += [] if workspace.is_primary(main) else layout.subfolders(main, dot=False)
    return [sub for sub in held if workspace.bare_common(sub if (sub / ".git").exists() else None, sub) is not None]


def new_name(answers, folder):
    """The name of the repo setup creates: --create's, else the folder's."""
    return answers.create.split("/", 1)[1] if answers.create else folder.name


def in_place_plan(folder, name):
    """The Plan converting the checkout holding folder, or the folder of checkouts, in place, as epc
    convert --worktrees does; name names a checkout without origin, whose origin refusal the new repo
    answers."""
    root, moves, refusals = workspace.in_place(folder, name)
    plan = workspace.Plan(root, None, moves, refusals, in_place=True, worktrees=True, rerun="epc convert --worktrees")
    if name is not None:
        plan.refusals = [refusal for refusal in plan.refusals if "has no origin" not in str(refusal)]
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


# (command, the text of a doctor line it fixes): the fixes --apply runs at the root.
FIXES = (("epc sync", "epc sync"), ("epc install", "epc install at the workspace root"))
# A doctor line on a repo's settings on the host: epc host setup's, the user's.
SETTINGS = re.compile(r"Settings >|settings (are )?unread")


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
        return [command for command, named in FIXES if any(named in line for line in lines)]

    def fixed(self, line):
        return any(named in line for _, named in FIXES)

    def adopts(self, line):
        """Whether line names a guest's missing check, which its adoption's --check answers."""
        return line.split(":", 1)[0] in self.guests and "holds no check" in line

    def items(self):
        """The lines no fix covers, settings lines and guests' missing checks aside, each the agent's
        item."""
        return [line for line in self.problems + self.notices
                if not self.fixed(line) and not SETTINGS.search(line) and not self.adopts(line)]

    def settings(self):
        """The repos (by the folder doctor names) whose settings on the host differ from the kit's."""
        return list(dict.fromkeys(line.split(":", 1)[0] for line in self.notices if "Settings >" in line))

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

    prefix = "epc doctor: "
    errors = [line for line in run.stderr.splitlines() if line.strip()]
    if run.returncode != 0 and (not errors or any(not line.startswith(prefix) for line in errors)):
        return Doctor([f"epc doctor exited {run.returncode}" + (f": {errors[-1]}" if errors else "")], [])
    errors = [line for line in errors if line.startswith(prefix)]
    problems = [line[len(prefix):] for line in errors if not re.fullmatch(r"[0-9]+ failed", line[len(prefix):])]
    notices = [line.removeprefix(prefix) for line in run.stdout.splitlines()
               if line.strip() and not line.endswith(" ok")]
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
        entries = list(releases.cache.glob(f"{prefix}*.commit"))
    except OSError:
        return None
    for entry in entries:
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
        return Repo(name, url, local, f"adopted: {rel} holds {layout.CONFIG}", primary=primary, stage=ADOPTED)
    skip, unread = host.offer(url)
    repo = Repo(name, url, local, skip, unread, primary=primary)
    adoption = state.adoption
    if skip and skip.startswith("adopted"):
        repo.stage = MERGED
    if adoption is None or name not in adoption.adopting:
        return repo
    repo.task = adoption.tasks.get(name, (None, ""))[0]
    repo.pull = host.pull(url)
    if repo.pull is not None:
        repo.stage = {"merged": MERGED, "closed": CLOSED, "draft": DRAFT}.get(repo.pull.state, READY)
    elif repo.task and local and workspace.read_git("rev-parse", "--verify", "-q", f"refs/heads/{repo.task_branch}",
                                                     cwd=primary) is not None:
        held = workspace.read_git("cat-file", "-e", f"refs/heads/{repo.task_branch}:{layout.CONFIG}", cwd=primary)
        repo.stage = BRANCH if held is None else TASK
    return repo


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
            out.append(workspace.Refusal(f"{target} exists", "move it aside, then run epc setup again"))
    return out


def refusal_lines(found):
    return [f"refused: {refusal} (the {'user' if USER_FIX.search(str(refusal)) else 'agent'}'s fix)"
            for refusal in found]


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
        out.append(("Its visibility", DEFAULT_VISIBILITY, "--visibility public|private|internal"))
    if state.kind == FILES or state.unborn:
        out.append(("The paths of its first commit",
                    ",".join(first_commit_paths(state.home)) or "none; required", "--commit <path>,..."))
    if state.kind == MIXED:
        out.append(("The workspace's folder, which the checkouts move into", DEFAULT_DIR, "--dir <dir>"))
    offered = candidates(repos)
    default = ",".join(default_adopt(state, repos)) or "none"
    unread = [repo.name for repo in offered if repo.unread]
    if state.kind in (EMPTY, NO_REPOS):
        verb = "cloned" if state.kind == EMPTY else "added"
        out.append((f"Adopt the epicycle workflow in the {verb} repo, where setup finds it adoptable",
                    f"the {verb} repo where adoptable", "--adopt <repo>|none"))
    elif unread:
        out.append((f"The repos to adopt the epicycle workflow in once gh is logged in; setup reads "
                    f"{', '.join(unread)} as guests", default, "--adopt <repo>,...|none"))
    elif state.kind == FILES:
        out.append((f"Adopt the epicycle workflow in the new repo, or with --url in the cloned repo where setup "
                    f"finds it adoptable", f"{name}, or with --url the cloned repo where adoptable",
                    "--adopt <repo>,...|none"))
    elif offered:
        out.append(("The repos to adopt the epicycle workflow in", default, "--adopt <repo>,...|none"))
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


def host_steps(state, answers, repos):
    """Whether the plan reaches GitHub: a new repo, or adoption of a repo there."""
    if state.kind == NO_ORIGIN or (state.kind == FILES and not answers.url):
        return True
    return any(repo.offered and provider.provider(repo.url or "")[0] is not None for repo in repos) or (
        state.kind == EMPTY)


def ask(state, repos, host, answers):
    """The lines of plain setup: the state, then the questions as one block."""
    out = found_lines(state, repos)
    found = refusals(state, answers)
    if found:
        return out + refusal_lines(found) + ["Fix each refusal, then run epc setup again."]
    out.append("Questions:")
    if host_steps(state, answers, repos):
        out += [f"  Before --apply, the user runs: {step}" for step in host.prerequisites()]
    asked = questions(state, repos, host.login())
    for number, (text, default, flag) in enumerate(asked, 1):
        out.append(f"  {number}. {text}. Default: {default}. Flag: {flag}")
    if not asked:
        out.append("  none")
        return out + ["Run epc setup --plan."]
    return out + ["Ask the user all of them in one message, then run epc setup --plan <flags>."]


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
    out = Answers(**{name: getattr(answers, name) for name in ("url", "create", "visibility", "commit", "dir",
                                                                "adopt", "check", "checkout_setup")})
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


def plan_lines(state, answers, repos, host, env):
    """Every step --apply takes, then the closing line; the refusals in its place where any
    stands."""
    root = workspace_root(state, answers)
    out = found_lines(state, repos)
    if host_steps(state, answers, repos):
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
    found = refusals(state, answers)
    if found:
        return out + [f"  {step}" for step in steps] + refusal_lines(found) + [
            "Fix each refusal, then run epc setup --plan again."]
    command = shlex.join(["epc", "setup", "--apply", *answers.flags()])
    steps.append(restart(env, root, state.folder, command))
    adopted = [repo for repo in repos if repo.name in answers.adopt]
    if adopted:
        unread = [repo.name for repo in adopted if repo.unread]
        waits = f", once setup reads {', '.join(unread)} on GitHub" if unread else ""
        steps.append(f"adopt {', '.join(repo.name for repo in adopted)} in the feature {FEATURE}{waits}: its issue in "
                     f"{adopted[0].name}, a task per repo running epc install and the repo's check, the task review, "
                     "the landing opening each repo's draft PR, the final review, and each PR marked ready")
        for repo in adopted:
            check = answers.check.get(repo.name)
            setup = answers.checkout_setup.get(repo.name)
            steps.append(f"{repo.name}: " + (f"check {check}" if check else
                                             "no check; its PR takes deliver's no-check item")
                         + (f"; checkout setup {setup}" if setup else ""))
    else:
        steps.append("adopt no repo")
    return out + [f"  {step}" for step in steps] + [
        f"Show the user this plan; once they confirm, run {command}"]


# --- in a workspace -----------------------------------------------------------------------------


def on_github(state, answers, repos):
    """Whether the workspace reaches GitHub: an origin there, or a repo yet to add."""
    return any(provider.provider(repo.url or "")[0] is not None for repo in repos) or (
        state.kind == NO_REPOS and (answers.url is None or provider.provider(answers.url)[0] is not None))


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
    """The pending review restated, closing with the command passing it."""
    names = ", ".join(repo.name for repo in repos)
    if stop == "task":
        branches = ", ".join(f"{repo.name} {repo.task_branch} in "
                             f"{layout.path(state.workspace, repo.name, FEATURE, repo.task)}" for repo in repos)
        work = f"run a worker-tier reviewer on each repo's task branch: {branches}"
    else:
        work = (f"run deliver's Final review of the feature {FEATURE} across its PRs: "
                + ", ".join(web_url(repo.pull) for repo in repos))
    return [f"pending: the {STOPS[stop].lower()} review of {names}, its line under Reviews of {state.adoption.url}",
            f"  {work}",
            f"Once its findings are settled, run epc setup --apply --reviewed {stop}"]


def ask_workspace(state, repos, host, answers):
    """The lines of plain setup in a workspace: the state, then a pending stop restated, or the
    questions as one block, a ready workspace's offers ahead of them."""
    out = workspace_found_lines(state, repos)
    stop = state.adoption.pending(repos) if state.adoption is not None else None
    if stop is not None:
        return out + review_lines(state, *stop)
    asked = questions(state, repos, host.login())
    if state.ready:
        out.append("ready: epc doctor passes and no adoption is under way; " + (
            "doctor's fixes and items wait, which epc setup --plan lists" if state.doctor.pending else "nothing to do"))
        offers = [f"  the user runs epc host setup to apply the kit's settings to {folder}, whose settings differ"
                  for folder in state.doctor.settings()]
        if asked:
            offers.append("  adopting the epicycle workflow, through the questions below")
        out += ["offers, made on each run:", *offers] if offers else []
        if not asked:
            return out
    out.append("Questions:")
    if on_github(state, answers, repos):
        out += [f"  Before --apply, the user runs: {step}" for step in host.prerequisites()]
    for number, (text, default, flag) in enumerate(asked, 1):
        out.append(f"  {number}. {text}. Default: {default}. Flag: {flag}")
    if not asked:
        out.append("  none")
        return out + ["Run epc setup --plan."]
    return out + ["Ask the user all of them in one message, then run epc setup --plan <flags>."]


def remaining(state, repo, answers):
    """The adoption steps repo has left, in order."""
    url = web_url(repo.pull) if repo.pull else None
    if repo.stage == READY:
        return [f"the user merges its PR {url}"]
    if repo.stage == CLOSED:
        return [f"its PR {url} closed unmerged: the user's gh pr reopen {url}, or on the user's word "
                f"epc setup --apply --end {repo.name}"]
    adoption = state.adoption
    reviewed = (lambda stop: adoption is not None and adoption.reviewed(stop, repo.name))
    branch = (workspace.default_branch(repo.primary) if repo.local else None) or "its default branch"
    steps = []
    if repo.stage is None:
        steps.append("add its task worktree, run epc install there and commit its files")
    if repo.stage == BRANCH:
        steps.append(f"run epc install in its task worktree {layout.path(state.workspace, repo.name, FEATURE, repo.task)} "
                     "and commit its files")
    if repo.stage in (None, BRANCH, TASK):
        check, setup = answers.check.get(repo.name), answers.checkout_setup.get(repo.name)
        steps.append((f"checkout setup {setup}, then " if setup else "")
                     + (f"check {check}, committed in {layout.CONFIG}" if check
                        else "no check; its PR takes deliver's no-check item"))
        if not reviewed("task"):
            steps.append("the task review")
        steps.append(f"land the task: epc worktree squash, opening its draft PR into {branch}")
    if not reviewed("final"):
        steps.append("the final review")
    steps.append(f"wait on its checks: epc watch --pr {repo.pull.number if repo.pull else '<n>'}")
    steps += ["mark it ready: epc pr ready", "the user merges it"]
    return steps


def workspace_plan_lines(state, answers, repos, host):
    """Every step --apply takes in the workspace, then the closing line."""
    root = state.folder
    out = workspace_found_lines(state, repos)
    if on_github(state, answers, repos):
        out += [f"before --apply, the user runs: {step}" for step in host.prerequisites()]
    out.append("the plan:")
    steps = []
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
    adopted = [repo for repo in repos if repo.name in answers.adopt]
    working = [repo for repo in adopted if repo.stage not in (MERGED, ADOPTED)]
    if working:
        unread = [repo.name for repo in working if repo.unread]
        waits = f", once setup reads {', '.join(unread)} on GitHub" if unread else ""
        issue = (f"its issue {state.adoption.url}" if state.adoption is not None
                 else f"opening its issue {ISSUE_TITLE} in {working[0].name}")
        steps.append(f"adopt {', '.join(repo.name for repo in working)} in the feature {FEATURE}, {issue}{waits}; "
                     "each step runs for every repo before the next")
        steps += [f"{repo.name}: " + "; ".join(remaining(state, repo, answers)) for repo in working]
    steps += [f"{repo.name}: {repo.skip}; no step remains" for repo in adopted if repo.stage == ADOPTED]
    if not adopted:
        steps.append("adopt no repo")
    steps += [f"skip {repo.name}: {repo.skip}" for repo in repos
              if repo.skip and repo.stage not in (ADOPTED, MERGED)]
    command = shlex.join(["epc", "setup", "--apply", *answers.flags()])
    return out + [f"  {step}" for step in steps] + [f"Show the user this plan; once they confirm, run {command}"]


# --- the building -----------------------------------------------------------------------------


def dropped(answers, names):
    """answers less those named."""
    return replace(answers, **{name: {} if name in ("check", "checkout_setup") else None for name in names})


def apply_command(answers):
    return shlex.join(["epc", "setup", "--apply", *answers.flags()])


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
    done = subprocess.run(argv, cwd=cwd, env=config.project_env(), stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        raise Failure(f"{shown} exited {done.returncode}; fix what it names, then run {rerun}")


def run_epc(args, cwd, rerun):
    run_step([*epc_argv(), *args], cwd, rerun, shlex.join(["epc", *args]))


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
    return ["Questions:",
            f"  1. The workspace's folder, which the checkouts move into. Default: {DEFAULT_DIR}. Flag: --dir <dir>",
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
        return found_lines(state, repos) + refusal_lines(found) + [
            f"Fix each refusal, then run {apply_command(full)}"]
    build(state, full, apply_command(full))
    root = workspace_root(state, full)
    return [f"built the workspace {root}", sentence(restart(env, root, folder, apply_command(full)))]


def apply_workspace(held, given, host):
    """The lines of --apply in a workspace: epc repo add where it holds no repos, then the plan."""
    state, repos = examine_workspace(held, host)
    answers = dropped(given, [name for name in BUILDING if not (name == "url" and state.kind == NO_REPOS)])
    refuse_unasked(state, answers)
    if state.kind == NO_REPOS:
        repos = read_repos(state, answers, host)
        full = resolved(state, answers, repos, host)
        if answers.adopt is None and state.adoption is None:
            return workspace_plan_lines(state, full, repos, host)
        run_epc(["repo", "add", answers.url], state.folder, apply_command(full))
        state, repos = examine_workspace(held, host)
        answers = dropped(answers, ["url"])
    return workspace_plan_lines(state, resolved(state, answers, repos, host), repos, host)


# --- the command --------------------------------------------------------------------------------


def main(args, cwd=None, env=None):
    """Plain epc setup, epc setup --plan or epc setup --apply; prints its lines."""
    cwd = Path(cwd or Path.cwd()).resolve()
    env = os.environ if env is None else env
    answers = answers_of(args)
    if (args.reviewed or args.end) and not args.apply:
        raise Failure("--reviewed and --end go with --apply")
    if args.reviewed or args.end:
        raise Failure("--reviewed and --end pass the adoption's steps, which --apply prints as its plan in this "
                      "release; run epc setup --apply without them")
    if answers.given() and not (args.plan or args.apply):
        raise Failure("answers go with --plan: epc setup --plan <flags>")
    held = layout.find_workspace(cwd)
    if held is not None:
        host = Host()
        try:
            if args.apply:
                lines = apply_workspace(held, answers, host)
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
