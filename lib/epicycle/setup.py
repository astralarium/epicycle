"""`epc setup`: reads a folder and the code host, then prints setup's questions or its plan; writes
nothing.

Outside a workspace the folder's State decides both: an empty folder clones into itself; a folder
without a checkout clones into <name>, or becomes a new GitHub repo; checkouts convert in place,
or into --dir beside other files; a linked worktree points to its primary checkout. Plain setup
prints the State, then one block of numbered questions, each with its default and the flag
carrying its answer. --plan takes those flags and prints every step --apply takes, closing with
the --apply command spelling every answer, defaults included.
"""

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import config, layout, provider, workspace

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
}
# The answers a URL leaves to the cloned repo.
CLONED = ("create", "visibility", "commit", "check", "checkout_setup")

# A convert refusal whose fix is the user's: it moves, renames or finishes the user's work, or
# takes a value only the user knows.
USER_FIX = re.compile(r"by hand|finish or abort|move it|rename|bring it back|deinit|<[a-z]")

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


@dataclass
class Repo:
    """A repo setup reads."""

    name: str  # its name in the workspace
    url: str  # its origin; None for a repo yet to create
    local: bool  # cloned here; a repo yet to clone takes no check
    skip: str = None  # why it takes no adoption offer
    unread: str = None  # why the host went unread

    @property
    def offered(self):
        return self.skip is None

    def line(self):
        where = f" ({self.url})" if self.url else ""
        state = self.skip or self.unread or "adoptable"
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
    """

    kind: str
    folder: Path
    plan: object = None
    convert: str = "epc convert --worktrees"
    repos: list = field(default_factory=list)
    primary: Path = None
    others: list = field(default_factory=list)
    top: Path = None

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
        name = None
        if kind == CLONE and not (workspace.read_git("remote", "get-url", "origin", cwd=top)):
            kind, name = NO_ORIGIN, new_name(answers, top)
        return State(kind, folder, plan=in_place_plan(folder, name), top=top)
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


# --- reading the repos --------------------------------------------------------------------------


def read_repos(state, answers, host):
    """The Repos of the workspace state builds: the clone of --url, the new repo, or each checkout
    the plan converts, each with its adoption offer."""
    if state.kind in (EMPTY, FILES) and answers.url:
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
    if state.kind == EMPTY:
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
        if target.exists() or target.is_symlink():
            out.append(workspace.Refusal(f"{target} exists", "move it aside, then run epc setup again"))
    return out


def refusal_lines(found):
    return [f"refused: {refusal} (the {'user' if USER_FIX.search(str(refusal)) else 'agent'}'s fix)"
            for refusal in found]


# --- the questions ------------------------------------------------------------------------------


def candidates(repos):
    """The repos adoption may take: each offered."""
    return [repo for repo in repos if repo.offered]


def questions(state, repos, login):
    """(text, default, flag) of each question state calls for."""
    out = []
    name = state.home.name
    if state.kind == EMPTY:
        out.append(("The URL of the repo to clone into this folder", "none; required", "--url <url>"))
    if state.kind == FILES:
        out.append(("The URL of the repo to clone into a new folder here; none makes this folder a new repo",
                    "none", "--url <url>"))
    if state.kind in (FILES, NO_ORIGIN):
        out.append(("The new GitHub repo" + (" (for no --url)" if state.kind == FILES else ""),
                    f"{login or '<login>'}/{name}", "--create <owner>/<name>"))
        out.append(("Its visibility", DEFAULT_VISIBILITY, "--visibility public|private|internal"))
    if state.kind == FILES:
        out.append(("The paths of its first commit",
                    ",".join(first_commit_paths(state.folder)) or "none; required", "--commit <path>,..."))
    if state.kind == MIXED:
        out.append(("The workspace's folder, which the checkouts move into", DEFAULT_DIR, "--dir <dir>"))
    offered = candidates(repos)
    unread = [repo.name for repo in offered if repo.unread]
    if state.kind == EMPTY:
        out.append(("Adopt the epicycle workflow in the cloned repo, where setup finds it adoptable",
                    "the cloned repo where adoptable", "--adopt <repo>|none"))
    elif unread:
        out.append((f"The repos to adopt the epicycle workflow in once gh is logged in; setup reads "
                    f"{', '.join(unread)} as guests", ",".join(repo.name for repo in offered),
                    "--adopt <repo>,...|none"))
    elif state.kind == FILES:
        out.append((f"Adopt the epicycle workflow in the new repo, or with --url in the cloned repo where setup "
                    f"finds it adoptable", f"{name}, or with --url the cloned repo where adoptable",
                    "--adopt <repo>,...|none"))
    elif offered:
        out.append(("The repos to adopt the epicycle workflow in", ",".join(repo.name for repo in offered),
                    "--adopt <repo>,...|none"))
    for repo in offered:
        if not repo.local:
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


def refuse_unasked(state, answers):
    """Refuses each answer the state asks no question for."""
    takes = TAKES[state.kind]
    if answers.url:
        takes = [name for name in takes if name not in CLONED]
    unasked = [name for name in answers.given() if name not in takes]
    if unasked:
        flags = ", ".join("--" + name.replace("_", "-") for name in unasked)
        raise Failure(f"{state.folder} is {state.kind}{' to clone into' if answers.url else ''}, which takes no "
                      f"{flags}; drop it, as epc setup's questions show")


def resolved(state, answers, repos, host):
    """answers with each default filled in; refuses an answer naming a repo that takes none."""
    out = Answers(**{name: getattr(answers, name) for name in ("url", "create", "visibility", "commit", "dir",
                                                                "adopt", "check", "checkout_setup")})
    if state.kind == EMPTY and not out.url:
        raise Failure(f"{state.folder} is {EMPTY}; name the repo to clone: --url <url>")
    takes = TAKES[state.kind]
    new = state.kind == NO_ORIGIN or (state.kind == FILES and not out.url)
    if new:
        login = host.login()
        if out.create is None and login is None:
            raise Failure("the new repo's owner is unread; log in to GitHub, gh auth login, or name it: "
                          "--create <owner>/<name>")
        out.create = out.create or f"{login}/{state.home.name}"
        out.visibility = out.visibility or DEFAULT_VISIBILITY
    if state.kind == FILES and new:
        out.commit = out.commit if out.commit is not None else first_commit_paths(state.folder)
        if not out.commit:
            raise Failure(f"{state.folder} holds no path for the first commit; name them: --commit <path>,...")
    if "dir" in takes:
        out.dir = out.dir or DEFAULT_DIR
    offered = {repo.name: repo for repo in candidates(repos)}
    if out.adopt is None:
        out.adopt = list(offered)
    named = {repo.name: repo for repo in repos}
    for name in out.adopt:
        if name not in named:
            raise Failure(f"--adopt {name}: no such repo here; name one of {', '.join(named) or 'none'}")
        if name not in offered:
            raise Failure(f"--adopt {name}: {named[name].skip}; drop it")
    for flag, given in (("--check", out.check), ("--checkout-setup", out.checkout_setup)):
        for name in given:
            if name not in out.adopt:
                raise Failure(f"{flag} {name}=…: {name} is no repo to adopt here; adopt it, or drop the {flag}")
            if not named[name].local:
                raise Failure(f"{flag} {name}=…: {name} is yet to clone and takes none now; deliver's no-check item "
                              "sets it later")
    return out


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
    if root == state.folder:
        steps.append(f"restart the session in the workspace: {resume_step(env, root)}; then say: continue setup. "
                     f"A fresh session at {root} runs instead: {command}")
    else:
        steps.append(f"open a new agent session at {root} and run: {command}")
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


# --- the command --------------------------------------------------------------------------------


def main(args, cwd=None, env=None):
    """Plain epc setup, or epc setup --plan; prints its lines."""
    cwd = Path(cwd or Path.cwd()).resolve()
    env = os.environ if env is None else env
    answers = answers_of(args)
    if args.apply:
        raise Failure("--apply takes no step in this release; epc setup --plan prints each step it takes")
    if (args.reviewed or args.end) and not args.apply:
        raise Failure("--reviewed and --end go with --apply")
    held = layout.find_workspace(cwd)
    if held is not None:
        raise Failure(f"{held} is a workspace already; epc doctor checks it")
    if answers.given() and not args.plan:
        raise Failure("answers go with --plan: epc setup --plan <flags>")
    state = examine(cwd, answers)
    if state.kind == LINKED:
        print(f"found: {cwd}, {LINKED}")
        print(f"Run setup in its primary checkout: cd {shlex.quote(str(state.primary))} && epc setup")
        return 0
    host = Host()
    if args.plan:
        refuse_unasked(state, answers)
    repos = read_repos(state, answers, host)
    if not args.plan:
        lines = ask(state, repos, host, answers)
    else:
        lines = plan_lines(state, resolved(state, answers, repos, host), repos, host, env)
    print("\n".join(lines))
    return 0
