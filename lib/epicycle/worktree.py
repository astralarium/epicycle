"""`epc worktree add`, `remove`, `merge` and `check`, and the task worktrees of `epc task start`, `finish`
and `cancel`: feature and task folders at the layout's paths, each checkout with its setup run after
its creation and its teardown before its removal; a task lands on its feature branch as one commit,
a base's new commits as one merge commit.

Each check epc runs, and a landing's or a merge's commit whose hook runs the check, takes the
machine's check turn through `epc lock`, the launcher found as epc on PATH.

A feature worktree sits at <ws>/<branch folder>/<repo> on its branch, created from its base after
a fetch; in a repo listing upstream, a new branch based on origin's default branch starts at
upstream's. Its base and peer choice go to the branch's config. A branch origin holds, taken with
--take, starts at origin's, tracking it; a local one origin's holds ahead fast-forwards to it. The
task <repo>#<n>.<k> has its worktree at <ws>/.tasks/<branch folder>/<repo>-<n>.<k>/<repo> on
task/<feature branch>/<repo>-<n>.<k>, created from the feature branch's head. Every other repo of
a folder sits in it as a peer: detached, locked with the reason `epicycle peer`, at origin's
default branch in a feature folder, at the feature folder's HEAD for that repo in a task folder.
Git names each worktree after its branch folder, a task's adding its task folder; a peer's name
opens with -, a task folder's with --, which no branch folder does. A feature goes once origin's
default branch and its base hold its commits, or, through `epc worktree remove <branch>`, once the
head of its PR closed unmerged holds them; a task once its feature branch holds them. Each goes with
its branch, its folder's peers and the folders it leaves empty. A cancelled task, or a dropped
merge, goes with its work (discard). A landing fetches origin and fast-forwards the feature worktree
to origin's feature branch, refusing one diverged from it; builds the task's one commit in the task
worktree; with the agents' app, refuses a feature whose issue's Owner line names another bot; pushes
the commit to origin's feature branch; and only then fast-forwards the feature worktree to it. A push
refused where origin's branch moved takes one rebuild onto its new head; any other refused push keeps
every branch as it was. A merge builds its merge commit alike, in the task worktree of the task
`merge`, which stays where origin's branch moved. A landing origin holds whose local fast-forward
failed, and a landed task's finish, land nothing again, redoing the steps left. With the agents' app,
a landing in a repo on GitHub names its bot as author, and its push goes to the HTTPS URL of the
workspace's entry with the app's token, read at each push, which a credential helper bound to the
host the push reaches gives git for that command alone; where the app gives no token, a landing
refuses before its build. A repo without origin, and in an agent session without the app every repo,
lands locally, its push and host steps waiting. A check runs check.merge in a feature worktree and
records the head it passed on in the branch's config.
"""

import contextlib
import functools
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import agent, body, commit_message, config, hooks, launcher, layout, provider, tracking, workspace
from .branches import default_base, has_ref, task_branch
from .layout import TASK, TASK_FORM, folder_task, task_folder
from .workspace import Failure, git

# Branch config key of a feature: the branch it was cut from and merges into.
BASE_KEY = "epicycleBase"
# Branch config key of a feature: the commit a new branch was created at; unset for a branch taken as it is.
START_KEY = "epicycleStart"
# Branch config key of a feature: the --peers choice its folder was made with; unset for every repo.
PEERS_KEY = "epicyclePeers"
NO_PEERS = "none"
# Branch config key of a feature: the head its check.merge passed on, which epc pr ready reads.
CHECKED_KEY = "epc-checked"
# The task of a merge of a feature's base into it.
MERGE_TASK = "merge"
# The folder beside a new worktree's place where git creates it under its worktree name.
STAGE = ".epicycle-add"
# The environment variable holding the app's token for the credential helper of a push.
PUSH_TOKEN = "EPICYCLE_PUSH_TOKEN"
# git's credential helper giving the token of PUSH_TOKEN as an installation token's password.
HELPER = (f'!f() {{ if [ "$1" = get ]; then echo username=x-access-token; echo "password=${PUSH_TOKEN}"; fi; }}; '
          "f")
# epc lock's exit status of a refusal, the command unrun.
TURN_REFUSED = 75
# Python run as `<python> -I -c MAP <command>...`: runs the command as its child, in its process group, with its
# descriptors, the turn's among them, and default signal dispositions, SIGPIPE's and SIGXFSZ's included; exits with
# the command's exit status, 75 made 1, 128 + n for a command ended by signal n. A termination or a hangup, held back
# until the command starts, ends the command's whole tree. Each round lists the descendants of this
# process and of each process an earlier round reached, which keeps a process whose parent died in the tree, a
# reached process known by its pid and its start time, so a pid reused by another process stays outside it; stops
# each until a listing finds none new, so none forks past the signal; sends the signal to each it has not yet sent it
# to, and resumes them. The listing reads PROC/<pid>/stat (state, parent, start time in clock ticks) where PROC
# lists this process, else ps; a zombie stays outside it. The rounds repeat while one of them lives; a second
# termination or hangup two clock seconds or more after the first, or GRACE seconds after it, kills each instead;
# one user action reaches the process several ways within milliseconds, and those count as the first. A process it
# cannot signal stays outside the tree. An interrupt, which the terminal sends the whole group, is ignored. A
# signal ignored at the start stays ignored and is passed to no one.
MAP = r"""
import errno, os, signal, subprocess, sys, time
GRACE, AGAIN, ROUND, PROC = 10, 2, 0.1, "/proc"
child, pending, killing, first = None, [], [], []

def table():
    # ({ppid: [pid]}, {pid: start key}) of the live processes, from PROC's stat files else ps.
    children, live = {}, {}
    if os.path.isdir(PROC):
        for name in os.listdir(PROC):
            try:
                with open(os.path.join(PROC, name, "stat")) as stat:
                    data = stat.read()
                rest = data[data.rindex(")") + 2:].split()
                state, ppid, start = rest[0], int(rest[1]), rest[19]
            except (OSError, ValueError, IndexError):
                continue
            if name.isdigit() and state != "Z":
                children.setdefault(ppid, []).append(int(name))
                live[int(name)] = start
        if os.getpid() in live:
            return children, live
        children, live = {}, {}
    try:
        ps = subprocess.Popen(["ps", "-A", "-o", "pid=,ppid=,stat=,lstart="], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, universal_newlines=True)
    except OSError:
        return children, live
    for fields in (line.split() for line in ps.communicate()[0].splitlines()):
        if (len(fields) >= 4 and fields[0].isdigit() and fields[1].isdigit() and not fields[2].startswith("Z")
                and int(fields[0]) != ps.pid):
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
            live[int(fields[0])] = " ".join(fields[3:])
    return children, live

def tree(roots):
    children, live = table()
    found = {pid: start for pid, start in roots.items() if live.get(pid) == start}
    todo = [os.getpid(), *found]
    while todo:
        for pid in children.get(todo.pop(), ()):
            if pid not in found:
                found[pid] = live[pid]
                todo.append(pid)
    return found

def send(processes, signum):
    reached = set()
    for process in processes:
        try:
            os.kill(process[0], signum)
            reached.add(process)
        except OSError:
            pass
    return reached

def end(signum):
    reached, signalled = {}, set()
    deadline = time.monotonic() + GRACE
    while True:
        if time.monotonic() >= deadline:
            killing.append(signal.SIGKILL)
        stopped, skipped = set(), set()
        while True:
            new = set(tree(reached).items()) - stopped - skipped
            if not new:
                break
            stopped |= send(new, signal.SIGSTOP)
            skipped |= new - stopped
        if not stopped:
            return
        reached.update(stopped)
        signalled |= send(stopped - signalled, signum)
        if killing:
            send(stopped, signal.SIGKILL)
        send(stopped, signal.SIGCONT)
        time.sleep(ROUND)

def pass_on(signum, frame):
    now = time.monotonic()
    if child is None:
        pending.append(signum)
    elif first:
        if now - first[0] >= AGAIN:
            killing.append(signum)
    else:
        first.append(now)
        end(signum)
        child.send_signal(signum)

for signum, handler in ((signal.SIGTERM, pass_on), (signal.SIGHUP, pass_on),
                        (signal.SIGINT, lambda signum, frame: None)):
    if signal.getsignal(signum) is not signal.SIG_IGN:
        signal.signal(signum, handler)
try:
    child = subprocess.Popen(sys.argv[1:], close_fds=False)
except OSError as error:
    print(f"{sys.argv[1]}: {error.strerror or error}", file=sys.stderr)
    sys.exit(127 if error.errno in (errno.ENOENT, errno.ENOTDIR) else 126)
if pending:
    pass_on(pending[0], None)
status = child.wait()
sys.exit(128 - status if status < 0 else 1 if status == 75 else status)
"""
# Runs MAP in place of the shell epc lock starts: `$@` the command.
MAPPING = f'exec {shlex.quote(sys.executable or "python3")} -I -c {shlex.quote(MAP)}'
# The shell epc lock runs a check in, the check its one argument.
CHECK_SHELL = f'{MAPPING} /bin/sh -c "$1"'
# The shell epc lock runs a commit in, git's arguments its own: git's stderr joins its stdout.
COMMIT_SHELL = f'{MAPPING} "$@" 2>&1'
# Seconds the last complete line of epc lock's stderr waits before it shows: a refusal's line, the
# launcher exiting at once, shows in its failure alone.
HOLD = 0.2
# Seconds epc reads epc lock's pipes once the launcher exits.
DRAIN = 1.0
# {signal that ends epc while it runs epc lock: the signal passed on to the launcher first}; a launcher holding
# the turn ignores an interrupt.
ENDING = {signal.SIGTERM: signal.SIGTERM, signal.SIGHUP: signal.SIGHUP, signal.SIGINT: signal.SIGTERM}


def worktree_name(branch, task=None):
    """Git's name of the worktree: the branch folder, a task's followed by -<task folder>."""
    folder = layout.branch_folder(branch)
    return folder if task is None else f"{folder}-{task_folder(task)}"


def peer_name(branch, task=None):
    """Git's name of a peer in the folder of branch, or of its task: -<branch folder> and
    --<branch folder>-<task>. A branch folder opens with no -."""
    return "-" + worktree_name(branch) if task is None else "--" + worktree_name(branch, task)


def is_peer(target):
    """Whether the checkout at target is a linked worktree locked with the peer's reason."""
    gitdir = layout.gitdir_of(target)
    return gitdir is not None and layout.is_linked(gitdir) and layout.locked_as_peer(gitdir)


def base_of(primary, repo, ref):
    """(the base's branch name, the revision a branch is created from) of the base ref in primary,
    a branch name or origin/<name>. Origin's default branch starts from origin's ref, whose local
    copy only fast-forwards; any other branch from the local one, unless origin's ref holds it."""
    ref = ref.removeprefix("refs/heads/")
    ref = "origin/" + ref[len("refs/remotes/origin/"):] if ref.startswith("refs/remotes/origin/") else ref
    named = ref[len("origin/"):]
    if ref.startswith("origin/") and has_ref(primary, f"refs/remotes/origin/{named}"):
        return named, f"refs/remotes/origin/{named}"
    name, local, remote = ref, f"refs/heads/{ref}", f"refs/remotes/origin/{ref}"
    held = [found for found in (local, remote) if has_ref(primary, found)]
    if not held:
        raise Failure(f"the base {ref} names no branch of {repo}: neither a local branch nor one of origin")
    if len(held) == 1:
        return name, held[0]
    if name == hooks.default_branch("origin", cwd=primary) or is_ancestor(primary, local, remote):
        return name, remote
    return name, local


def is_ancestor(primary, older, newer):
    return subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=primary, capture_output=True,
                          env=config.project_env()).returncode == 0


def branch_config(primary, branch, key):
    """The value of branch.<branch>.<key> in the repo of primary; None where unset."""
    run = subprocess.run(["git", "config", "--get", f"branch.{branch}.{key}"], cwd=primary, capture_output=True,
                         text=True, env=config.project_env())
    return run.stdout.strip() if run.returncode == 0 else None


def held_configs(ws, branch, key):
    """(primary, value) of branch.<branch>.<key> in each repo of ws whose primary holds it, in order."""
    for repo in ws.repos:
        primary = layout.path(ws, repo)
        if (primary / ".git").is_dir():
            value = branch_config(primary, branch, key)
            if value is not None:
                yield primary, value


def held_config(ws, branch, key):
    """The value of branch.<branch>.<key> in the first repo of ws whose primary holds it; None for none."""
    return next((value for _, value in held_configs(ws, branch, key)), None)


def on_branch(ws, repo, branch):
    """Whether repo's feature worktree of branch is in its place, on branch."""
    held = checked_out(layout.path(ws, repo), branch)
    return held is not None and os.path.realpath(held) == os.path.realpath(layout.path(ws, repo, branch))


def checked_out(primary, branch):
    """The path of the worktree of the repo of primary that has branch checked out; None for none."""
    path = None
    for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


def check_name(primary, name, branch=None):
    """Refuses git's worktree name name where the repo of primary already holds a worktree of that
    name; branch: the branch the new worktree takes, named where another branch's worktree holds
    the name."""
    admin = layout.common_dir(layout.gitdir_of(primary)) / "worktrees" / name
    if not admin.exists():
        return
    held = registered(admin) or admin
    other = next((listed.branch for listed in worktrees(primary) if listed.path == os.path.realpath(held)), None)
    if branch is not None and other is not None and other != branch:
        raise Failure(f"git's worktree name {name} is taken in {primary} by {held}, the worktree of {other}; "
                      f"{other} and {branch} both take the name: remove that worktree, or name one of them another branch")
    raise Failure(f"git's worktree name {name} is taken in {primary} by {held}; remove that worktree, or "
                  f"run `git -C {shlex.quote(str(primary))} worktree prune`")


def registered(admin):
    """The worktree path the admin dir admin registers, a relative one read from admin; None where
    unreadable."""
    try:
        dotgit = Path((admin / "gitdir").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return Path(os.path.normpath(admin / dotgit)).parent


def clear_stale_peer(plan):
    """Removes the peer-locked worktree holding plan's worktree name where git registers it at
    plan's missing target: a peer folder deleted by hand."""
    admin = layout.common_dir(layout.gitdir_of(plan.primary)) / "worktrees" / plan.name
    held = registered(admin)
    if held is None or os.path.realpath(held) != os.path.realpath(plan.target):
        return
    if plan.target.exists() or not layout.locked_as_peer(admin):
        return
    git("worktree", "unlock", str(plan.target), cwd=plan.primary)
    git("worktree", "remove", str(plan.target), cwd=plan.primary)


class Plan:
    """One worktree to add.

    repo     the repo's name
    primary  its primary checkout
    target   the worktree's path
    branch   the branch it checks out; None for a peer
    name     git's name of the worktree
    start    the revision a new branch, or a peer, starts at; None to take the existing branch
    track    the new branch tracks its start, origin's branch of the same name
    config   branch config key -> value to write
    held     the target is a clean peer the worktree takes over
    source   a peer's start, or a new branch's start off its base, as printed
    """

    def __init__(self, repo, primary, target, branch, name, start=None, config=None, source=None, track=False):
        self.repo, self.primary, self.target, self.branch = repo, primary, target, branch
        self.name, self.start, self.config, self.track = name, start, config or {}, track
        self.held, self.source = False, source


def chosen_repos(ws, repos, cwd):
    """The repos named, each value a comma-separated list, each listed in ws with its primary
    checkout present; without any, the repo holding cwd, else the one repo of ws."""
    repos = [name.strip() for value in repos for name in value.split(",")]
    if "" in repos:
        raise Failure(f"--repo takes repo names separated by commas; it holds an empty one: {','.join(repos)}")
    if not repos:
        held = layout.place(ws, cwd).repo
        if held:
            repos = [held]
        elif len(ws.repos) == 1:
            repos = list(ws.repos)
        else:
            raise Failure(f"takes --repo <name> outside a checkout of a workspace of several repos: "
                          f"{', '.join(ws.repos) or 'none listed'}")
    out = []
    for repo in dict.fromkeys(repos):
        if repo not in ws.repos:
            raise Failure(f"the workspace holds no repo {repo}; it holds {', '.join(ws.repos) or 'none'}")
        primary = layout.path(ws, repo)
        if not (primary / ".git").is_dir():
            raise Failure(f"the primary checkout of {repo} is missing at {primary}")
        out.append(repo)
    return out


def peer_choice(ws, text):
    """The repos the --peers value text names: none for none; refuses a repo ws lacks."""
    if text == NO_PEERS:
        return []
    names = [name for name in text.split(",") if name]
    if not names:
        raise Failure(f"--peers takes <name>,… or {NO_PEERS}")
    unknown = [name for name in names if name not in ws.repos]
    if unknown:
        raise Failure(f"the workspace holds no repo {', '.join(unknown)}; it holds {', '.join(ws.repos)}")
    return names


def peer_repos(ws, choice):
    """The repos a folder made with the --peers value choice holds as peers; every repo for None.
    A held choice naming a repo ws no longer lists skips it."""
    if choice is None:
        return list(ws.repos)
    return [] if choice == NO_PEERS else [name for name in choice.split(",") if name in ws.repos]


def feature_peers(ws, branch, repos):
    """The Plan of each peer the folder of branch lacks among repos, each at origin's default
    branch after a fetch; a repo without its primary checkout is skipped."""
    out = []
    for repo in repos:
        primary, target = layout.path(ws, repo), layout.path(ws, repo, branch)
        if not (primary / ".git").is_dir() or target.exists() or target.is_symlink():
            continue
        git("fetch", "-q", "--prune", "origin", cwd=primary)
        default, ref = default_base(primary, repo)
        out.append(Plan(repo, primary, target, None, peer_name(branch), start=ref, source=f"origin/{default}"))
    return out


def task_peers(ws, feature, task, repos):
    """The Plan of each peer the task folder of feature lacks among repos: each held in the feature
    folder, at its HEAD there."""
    out = []
    for repo in repos:
        source, target = layout.path(ws, repo, feature), layout.path(ws, repo, feature, task)
        if not (source / ".git").exists() or target.exists() or target.is_symlink():
            continue
        head = git("rev-parse", "HEAD", cwd=source)
        out.append(Plan(repo, layout.path(ws, repo), target, None, peer_name(feature, task), start=head,
                        source=f"the HEAD of {source}"))
    return out


def upstream_start(ws, repo):
    """The ref of upstream's default branch in the primary checkout of repo, upstream fetched; refuses
    a primary lacking the remote the workspace lists."""
    primary = layout.path(ws, repo)
    if config.UPSTREAM not in git("remote", cwd=primary).splitlines():
        raise Failure(f"{primary} lacks the remote {config.UPSTREAM} the workspace's {layout.CONFIG} lists for "
                      f"{repo}; run `epc sync`")
    git("fetch", "-q", "--prune", config.UPSTREAM, cwd=primary)
    found = hooks.default_branch(config.UPSTREAM, cwd=primary)
    if not found:
        raise Failure(f"cannot read the default branch of the upstream of {primary}; run "
                      f"`git -C {shlex.quote(str(primary))} remote set-head {config.UPSTREAM} --auto`")
    ref = f"refs/remotes/{config.UPSTREAM}/{found}"
    if not has_ref(primary, ref):
        raise Failure(f"the upstream of {repo} holds no branch {found}, the default branch its HEAD names; "
                      f"run `git -C {shlex.quote(str(primary))} remote set-head {config.UPSTREAM} --auto`, or start "
                      "from another base with --base <branch>")
    return ref


def check_folder(ws, branch):
    """Refuses a feature whose branch folder matches another folder of ws ignoring case, as a
    case-insensitive disk holds both in one."""
    folder = layout.branch_folder(branch)
    twin = next((entry.name for entry in sorted(ws.root.iterdir())
                 if entry.name != folder and entry.name.lower() == folder.lower()), None)
    if twin:
        raise Failure(f"the folder {folder} of {branch} matches {ws.root / twin} ignoring case; name the feature "
                      "another branch")


def check_branch(branch, primary):
    run = subprocess.run(["git", "check-ref-format", "--branch", branch], cwd=primary, capture_output=True,
                         env=config.project_env())
    if run.returncode != 0:
        raise Failure(f"{branch!r} is no valid branch name")


def check_feature_name(branch):
    """Refuses a name outside `<type>/<rest>`, the type a commit type; check_branch refuses an empty
    rest."""
    kind, slash, _ = branch.partition("/")
    if kind not in commit_message.TYPES or not slash:
        raise Failure(f"{branch} is no feature name; name it <type>/<slug>, the type one of "
                      f"{', '.join(commit_message.TYPES)}")


def existing(primary, repo, branch, name, target):
    """The Plan of the worktree taking repo's existing local branch; refuses one checked out."""
    held = checked_out(primary, branch)
    if held:
        raise Failure(f"{branch} of {repo} is checked out in {held}")
    return Plan(repo, primary, target, branch, name)


def feature_plan(ws, repo, branch, base, based=None, take=False):
    """The Plan of repo's feature worktree on branch, origin fetched. An existing local branch is taken
    as it is. Its config takes the base the feature issue's Base line gives, else base where it holds
    none, refusing a different held base. take takes over a branch origin alone holds: it starts at
    origin's, tracking it, its config taking the base a new branch would and the merge base with it as
    its start commit; refuses a branch sharing no commit with that base. A new branch, refused outside
    `<type>/<slug>`, starts from base, else the issue's line's base, else origin's default branch; on
    origin's default branch in a repo listing upstream, from upstream's default branch; its config
    takes that base and its start commit. Refuses a base differing from the issue's line.
    based: the tracking.Based of the feature."""
    primary = layout.path(ws, repo)
    check_branch(branch, primary)
    target = layout.path(ws, repo, branch)
    name = worktree_name(branch)
    issue_base = based.bases.get(repo) if based else None
    if base is not None and based:
        refusal = based.refusal(repo, base_of(primary, repo, base)[0])
        if refusal:
            raise Failure(refusal)
    local, remote = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    if has_ref(primary, local):
        plan = existing(primary, repo, branch, name, target)
        if base is None and issue_base is not None:
            plan.config[BASE_KEY] = issue_base
        elif base is not None:
            found, held = base_of(primary, repo, base)[0], branch_config(primary, branch, BASE_KEY)
            if held is not None and held != found:
                raise Failure(f"{branch} of {repo} holds the base {held}; a branch keeps its base")
            plan.config[BASE_KEY] = found
        return plan
    if base is not None:
        found = base_of(primary, repo, base)
    elif issue_base is not None:
        found = base_of(primary, repo, issue_base)
    else:
        found = default_base(primary, repo)
    if has_ref(primary, remote):
        if not take:
            raise Failure(f"{branch} exists on origin; leave the branch, or at the user's word run "
                          f"`{take_command(ws, repo, branch)}`")
        run = subprocess.run(["git", "merge-base", remote, found[1]], cwd=primary, capture_output=True, text=True,
                             env=config.project_env())
        if run.returncode != 0:
            raise Failure(f"origin/{branch} shares no commit with its base {found[0]}; run "
                          f"`{take_command(ws, repo, branch, based=True)}`, naming the base it grew from")
        start = run.stdout.strip()
        return Plan(repo, primary, target, branch, name, start=remote, track=True,
                    config={BASE_KEY: found[0], START_KEY: start})
    check_feature_name(branch)
    start_ref, source = found[1], None
    if config.upstream(ws.repos[repo]) is not None and found[1] == f"refs/remotes/origin/{found[0]}" \
            and found[0] == hooks.default_branch("origin", cwd=primary):
        start_ref = upstream_start(ws, repo)
        source = start_ref[len("refs/remotes/"):]
    start = git("rev-parse", start_ref, cwd=primary)
    return Plan(repo, primary, target, branch, name, start=start, config={BASE_KEY: found[0], START_KEY: start},
                source=source)


def take_command(ws, repo, branch, based=False):
    """epc worktree add --take of branch in ws's repo; based: with --base <branch>."""
    named = shlex.join(["epc", "worktree", "add", branch, *(["--repo", repo] if len(ws.repos) > 1 else [])])
    return f"{named}{' --base <branch>' if based else ''} --take"


def forward_of(ws, repo, branch):
    """(the worktree holding repo's local branch or None, origin's ref) where origin's branch holds the
    local one ahead (behind_origin); None for none."""
    primary = layout.path(ws, repo)
    held = checked_out(primary, branch)
    held = Path(held) if held is not None else None
    remote = behind_origin(repo, primary, branch, held)
    return (held, remote) if remote is not None else None


def task_plan(ws, repo, feature, task):
    """The Plan of repo's task worktree on task/<feature>/<task>: the existing task branch as it
    is, else a new one from the feature branch's head."""
    primary = layout.path(ws, repo)
    branch = task_branch(feature, task)
    check_branch(branch, primary)
    target = layout.path(ws, repo, feature, task)
    name = worktree_name(feature, task)
    if has_ref(primary, f"refs/heads/{branch}"):
        return existing(primary, repo, branch, name, target)
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(f"{repo} holds no branch {feature}; run "
                      f"`epc worktree add {feature} --repo {repo}`")
    return Plan(repo, primary, target, branch, name, start=f"refs/heads/{feature}")


def take_over(plan):
    """Puts the clean peer at plan's target on plan's branch, unlocks it and renames its admin dir
    to plan's worktree name; the .git file follows, and git worktree repair checks the pair."""
    if plan.start is None:
        git("switch", "-q", plan.branch, cwd=plan.target)
    else:
        git("switch", "-q", "--track" if plan.track else "--no-track", "-c", plan.branch, plan.start,
            cwd=plan.target)
    git("worktree", "unlock", str(plan.target), cwd=plan.primary)
    admin = layout.gitdir_of(plan.target)
    renamed = admin.parent / plan.name
    admin.rename(renamed)
    (plan.target / ".git").write_text(f"gitdir: {renamed}\n", encoding="utf-8")
    git("worktree", "repair", str(plan.target), cwd=plan.primary)


def create(plan):
    """Adds the worktree of plan: git creates it under its worktree name in a stage folder beside
    its place, then moves it there, keeping the name; a locked peer moves by -f -f."""
    if plan.held:
        take_over(plan)
        return
    stage = plan.target.parent / STAGE
    made = [folder for folder in (*reversed(stage.parents), stage) if not folder.exists()]
    stage.mkdir(parents=True, exist_ok=True)
    staged = stage / plan.name
    try:
        if plan.branch is None:
            git("worktree", "add", "-q", "--detach", "--lock", "--reason", layout.PEER_LOCK, str(staged), plan.start,
                cwd=plan.primary)
            git("worktree", "move", "-f", "-f", str(staged), str(plan.target), cwd=plan.primary)
            return
        if plan.start is None:
            git("worktree", "add", "-q", str(staged), plan.branch, cwd=plan.primary)
        else:
            git("worktree", "add", "-q", "--track" if plan.track else "--no-track", "-b", plan.branch, str(staged),
                plan.start, cwd=plan.primary)
        git("worktree", "move", str(staged), str(plan.target), cwd=plan.primary)
    finally:
        for folder in reversed(made):
            with contextlib.suppress(OSError):
                folder.rmdir()
        with contextlib.suppress(OSError):
            stage.rmdir()


def check_peer(target):
    """Refuses the peer at target holding uncommitted changes or commits no branch holds."""
    if git("status", "--porcelain", cwd=target):
        raise Failure(uncommitted(target, "peer"))
    if git("rev-list", "-1", "HEAD", "--not", "--branches", "--remotes", cwd=target):
        raise Failure(f"the peer {target} holds commits no branch holds; run "
                      f"`git -C {shlex.quote(str(target))} branch <name>`")


def take_peer(plan):
    """Marks plan as taking over the peer at its target; refuses one check_peer refuses."""
    check_peer(plan.target)
    plan.held = True


def check_choice(ws, branch, chosen, choice):
    """Refuses the --peers value choice where a feature worktree of branch in a repo outside
    chosen holds another; an unset choice reads as the default."""
    for repo in ws.repos:
        target = layout.path(ws, repo, branch)
        if repo in chosen or not (target / ".git").exists() or is_peer(target):
            continue
        held = branch_config(layout.path(ws, repo), branch, PEERS_KEY)
        if held != choice:
            raise Failure(f"{branch} of {repo} holds the peers {held or 'of the default, every repo'}; "
                          f"a feature keeps its peers")


def add_all(ws, plans, base=None):
    """Creates each worktree of plans, writes its branch config and runs its setup, warning of a
    branch's checkout that holds no check; base names the start of a new branch whose config holds
    none. A failed creation stops; a failing setup keeps its worktree. Returns the failures."""
    failed = []
    for plan in plans:
        try:
            create(plan)
        except Failure as error:
            failed.append(str(error))
            break
        for key, value in plan.config.items():
            git("config", f"branch.{plan.branch}.{key}", value, cwd=plan.primary)
        if plan.branch is None:
            print(f"epc: added the peer {plan.target} at {plan.source}")
        else:
            how = (f"{plan.branch} from origin/{plan.branch}" if plan.track
                   else f"the new branch {plan.branch} from {plan.source or plan.config.get(BASE_KEY, base)}"
                   if plan.start
                   else plan.branch)
            print(f"epc: {'put the peer' if plan.held else 'added'} {plan.target} on {how}")
        sys.stdout.flush()
        try:
            commands = workspace.setup(ws, plan.repo, plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix the failure, then run the setup there again")
            continue
        if plan.branch is not None and commands.check_commit is None:
            config.warn_no_check("epc", plan.repo, plan.target)
    return failed


def add(branch, repos=(), base=None, peers=None, cwd=None, take=False):
    """Adds the feature worktree of branch in each repo of repos, fills its folder with the peers of
    the other repos, then runs each one's setup. An item in place of branch, as provider.parse_name
    reads it, names an open feature issue of the repo item_repo gives: its title names the branch.
    A repo whose feature worktree is on branch already, its held base the one base names, takes no
    worktree, with take a fast-forward to origin's branch. peers: the --peers value, limiting the
    feature folder's peers. take: takes over a feature origin holds (feature_plan, forward_of),
    refusing one no chosen repo's origin holds unless another bot owns it. With the agents' app, the
    feature issue's Owner line names its bot (tracking.Based.own); a plain add refuses a feature
    another bot owns. Every refusal comes before any worktree is added but one: another bot's take
    between the Owner line's read and the Base or Owner line's write raises tracking.Owned after the
    worktrees, each failure gathered printed first (tracking.owned_after). A failing setup keeps its
    worktree and exits 1."""
    cwd = Path(cwd or Path.cwd())
    ws = load(cwd)
    named = item_of(branch)
    if named is not None:
        repo = item_repo(ws, branch, named, list(repos), cwd)
        branch, repos = tracking.issue_branch(ws, repo, named[2], bare=named[1] is None and not repos), [repo]
    chosen = chosen_repos(ws, list(repos), cwd)
    check_folder(ws, branch)
    placed = [repo for repo in chosen if on_branch(ws, repo, branch) and (
        base is None or base_of(layout.path(ws, repo), repo, base)[0]
        == branch_config(layout.path(ws, repo), branch, BASE_KEY))]
    fresh = [repo for repo in chosen if repo not in placed]
    if peers is not None and fresh:
        peers = ",".join(peer_choice(ws, peers)) or NO_PEERS
        check_choice(ws, branch, fresh, peers)
    if not take and not fresh and not agent.has_app(ws.root):
        for repo in placed:
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
        return 0
    for repo in chosen if take else fresh:
        git("fetch", "-q", "--prune", "origin", cwd=layout.path(ws, repo))
    based = tracking.Based(ws, chosen, branch, base, take)
    check_owners(ws, chosen, branch, based, take)
    if not take and not fresh:
        for repo in placed:
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
        failed = [failure for repo in placed for failure in based.own(repo)]
        if failed:
            raise Failure("; ".join(failed))
        return 0
    plans = [feature_plan(ws, repo, branch, base, based, take) for repo in fresh]
    forwards = [(repo, *found) for repo, found in ((repo, forward_of(ws, repo, branch) if take else None)
                                                   for repo in chosen) if found]
    choice = peers if peers is not None else held_config(ws, branch, PEERS_KEY)
    for plan in plans:
        if choice is not None:
            plan.config[PEERS_KEY] = choice
        if is_peer(plan.target):
            take_peer(plan)
    peer_plans = feature_peers(ws, branch, [repo for repo in peer_repos(ws, choice) if repo not in chosen])
    check_places(plans, peer_plans)
    for repo, held, remote in forwards:
        move_to(layout.path(ws, repo), branch, held, remote)
    for repo in placed:
        if repo not in (found[0] for found in forwards):
            print(f"epc: {layout.path(ws, repo, branch)} is on {branch} already")
    failed = add_all(ws, plans + peer_plans)
    try:
        for plan in plans:
            if base is not None and (plan.target / ".git").exists():
                based.write(plan.repo, plan.config[BASE_KEY])
        for repo in chosen:
            if (layout.path(ws, repo, branch) / ".git").exists():
                failed += based.own(repo)
    except tracking.Owned:
        tracking.owned_after(failed)
        raise
    if failed:
        raise Failure("; ".join(failed))
    return 0


def check_owners(ws, chosen, branch, based, take):
    """Refuses, without take, a feature whose issue's Owner line names another bot (tracking.Based);
    with take, a branch no origin of chosen holds, unless another bot owns it."""
    if not take:
        held = next((found for found in map(based.other, chosen) if found), None)
        if held:
            raise Failure(tracking.owned_elsewhere(held, branch))
        return
    if any(has_ref(layout.path(ws, repo), f"refs/remotes/origin/{branch}") for repo in chosen) \
            or any(map(based.other, chosen)):
        return
    plain = shlex.join(["epc", "worktree", "add", branch, *(["--repo", ",".join(chosen)] if len(ws.repos) > 1 else [])])
    raise Failure(f"origin holds no {branch} in {', '.join(chosen)}; start it without --take: {plain}")


def item_of(text):
    """(host or None, owner/repo or None, number) of the item text names; None for a branch name."""
    try:
        return provider.parse_name(text)
    except ValueError:
        return None


def item_repo(ws, text, named, repos, cwd):
    """The repo of ws holding the issue text names, named its parse: the repo whose origin is the
    item's owner/repo, else the repo holding cwd, else the one repos names, else ws's one repo.
    Refuses repos chosen_repos refuses, several repos and repos naming another repo."""
    host, own, number = named
    origins = {name: tracking.served(ws, name) for name in ws.repos}
    given = chosen_repos(ws, repos, cwd) if repos else []
    if len(given) > 1:
        raise Failure(f"an item names one repo; pass one --repo: {','.join(given)} names {len(given)}")
    here = layout.place(ws, cwd).repo
    if own is not None:
        held = [name for name, (served, served_own) in origins.items() if served is not None
                and host in (None, served) and served_own.lower() == own.lower()]
        if not held:
            listed = ", ".join(served_own or name for name, (_, served_own) in origins.items()) or "none"
            raise Failure(f"the workspace holds no repo whose origin is {own}; it holds {listed}; run "
                          "`epc repo add <url>`")
        repo = held[0]
    else:
        repo = here or (given[0] if given else chosen_repos(ws, [], cwd)[0])
    if given and given[0] != repo:
        other = origins.get(given[0], (None, None))[1]
        fix = f", or `epc worktree add {other}#{number}`" if other else ""
        if own is not None:
            raise Failure(f"{text} names an issue of {repo}, whose origin is {own}, and --repo names {given[0]}; "
                          f"run `epc worktree add {own}#{number}`{fix}")
        raise Failure(f"{text} names {origins[repo][1] or repo}#{number} of this checkout's repo {repo}, and --repo "
                      f"names {given[0]}; run `epc worktree add {number}`{fix}")
    return chosen_repos(ws, [repo], cwd)[0]


def check_places(plans, peer_plans):
    """Refuses a worktree of plans whose target exists and a worktree name the repo holds."""
    taken = [str(plan.target) for plan in plans
             if not plan.held and (plan.target.exists() or plan.target.is_symlink())]
    if taken:
        raise Failure(f"{', '.join(taken)} exists")
    for plan in plans + peer_plans:
        check_name(plan.primary, plan.name, plan.branch)


def add_task(ws, repo, feature, task):
    """Adds the task worktree of feature in repo with the peers its folder lacks, then runs each
    one's setup; a task worktree on its branch in its place stays. Git's record of the task
    worktree, or of a peer, whose folder is gone goes first. Returns the failures."""
    primary, target = layout.path(ws, repo), layout.path(ws, repo, feature, task)
    if not target.exists() and any(listed.path == os.path.realpath(target) for listed in worktrees(primary)):
        git("worktree", "remove", str(target), cwd=primary)
    held = checked_out(primary, task_branch(feature, task))
    started = held is not None and os.path.realpath(held) == os.path.realpath(target)
    plans = [] if started else [task_plan(ws, repo, feature, task)]
    peer_plans = task_peers(ws, feature, task, [other for other in ws.repos if other != repo])
    for plan in peer_plans:
        clear_stale_peer(plan)
    check_places(plans, peer_plans)
    if started:
        print(f"epc: {target} is on {task_branch(feature, task)} already")
    return add_all(ws, plans + peer_plans, feature)


def check_feature_folder(repo, feature, at, fix):
    """Refuses the feature worktree of repo on feature at at that is missing, naming fix, detached or
    on another branch."""
    if not (at / ".git").exists() or is_peer(at):
        raise Failure(f"{feature} of {repo} has no feature worktree at {at}; run `{fix}`")
    switch = f"the user runs `git -C {shlex.quote(str(at))} switch {shlex.quote(feature)}`"
    if is_detached(at):
        raise Failure(f"the feature worktree {at} is detached; {switch}")
    held = git("branch", "--show-current", cwd=at)
    if held != feature:
        raise Failure(f"{at} has {held} checked out in place of {feature}; {switch}")


def folder_branch(primary, folder):
    """The feature branch of the branch folder folder: the one local branch of the repo of primary
    whose branch folder it is; None for none or several."""
    found = []
    for branch in git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=primary).splitlines():
        with contextlib.suppress(layout.LayoutError):
            if layout.branch_folder(branch) == folder:
                found.append(branch)
    return found[0] if len(found) == 1 else None


def fill_peers(ws, repos, skip=()):
    """Gives each feature folder of ws made with the default peers a peer of each of repos it
    lacks, then each of its task folders one at the feature folder's HEAD for that repo; runs each
    one's setup. A failing setup keeps its peer. skip: branch folders left as they are, task
    folders included. Returns the failures."""
    folders = {}
    for found in layout.checkouts(ws):
        if found.folder is None or found.folder in skip:
            continue
        if found.kind in ("feature", "task") and folders.get((found.folder, found.task)) is None:
            folders[(found.folder, found.task)] = folder_branch(layout.path(ws, found.repo), found.folder)
    failed = []
    for (folder, task), feature in sorted(folders.items(), key=lambda item: item[0][1] is not None):
        if feature is None:
            print(f"epc: kept {ws.root / folder} as it is: no one local branch takes the folder {folder}")
            continue
        if held_config(ws, feature, PEERS_KEY) is not None:
            continue
        try:
            plans = task_peers(ws, feature, task, repos) if task is not None else feature_peers(ws, feature, repos)
            for plan in plans:
                clear_stale_peer(plan)
                check_name(plan.primary, plan.name)
        except Failure as error:
            failed.append(str(error))
            continue
        failed += add_all(ws, plans)
    return failed


def add_peers(root, repo):
    """fill_peers of repo in the workspace at root; a failure exits 1."""
    failed = fill_peers(config.load_workspace(root), [repo])
    if failed:
        raise Failure("; ".join(failed))
    return 0


class Listed:
    """A worktree as `git worktree list --porcelain` gives it, a folder deleted by hand included.

    path    its real path
    branch  its branch; None where detached
    head    its HEAD commit
    locked  whether git holds it locked
    peer    whether its lock holds the peer's reason
    """

    def __init__(self, entry):
        self.path = os.path.realpath(entry["worktree"])
        self.branch = entry["branch"].removeprefix("refs/heads/") if "branch" in entry else None
        self.head, self.locked = entry.get("HEAD"), "locked" in entry
        self.peer = entry.get("locked") == layout.PEER_LOCK


def worktrees(primary):
    """The Listed of each worktree of the repo of primary."""
    out, entry = [], {}
    for line in git("worktree", "list", "--porcelain", cwd=primary).splitlines() + [""]:
        if not line:
            if entry:
                out.append(Listed(entry))
            entry = {}
            continue
        key, _, value = line.partition(" ")
        entry[key] = value
    return out


class Removal:
    """One worktree to remove.

    repo     the repo's name
    primary  its primary checkout
    target   the worktree's path
    branch   the branch it goes with; None for a peer
    peer     it is a peer, unlocked before its removal
    force    its uncommitted changes go with it
    closed   the PR of branch closed unmerged, whose unmerged commits go with it; None
    """

    def __init__(self, repo, primary, target, branch, peer=False, force=False, closed=None):
        self.repo, self.primary, self.target, self.branch, self.peer = repo, primary, target, branch, peer
        self.force, self.closed = force, closed


def has_origin(primary):
    return subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=primary, capture_output=True,
                          env=config.project_env()).returncode == 0


def landing(primary, repo):
    """(the branch a feature lands on, its ref, its label): origin's default branch; in a repo
    without an origin, the branch the primary checkout holds."""
    if has_origin(primary):
        default, ref = default_base(primary, repo)
        return default, ref, f"origin/{default}"
    branch = git("branch", "--show-current", cwd=primary)
    if not branch:
        raise Failure(f"the primary checkout {primary} of {repo} holds no branch, and {repo} no origin")
    return branch, f"refs/heads/{branch}", branch


def landed_refs(primary, repo, feature, task, remote_base=False):
    """(the refs holding the commits of a landed worktree, how to name them): a task's feature
    branch; a feature's landing branch and its base, an unset base reading as the default branch.
    remote_base: the base as origin holds it alone, in a repo with an origin."""
    if task is not None:
        if not has_ref(primary, f"refs/heads/{feature}"):
            raise Failure(f"{repo} holds no branch {feature}, the feature of task {task}")
        return [f"refs/heads/{feature}"], feature
    default, ref, label = landing(primary, repo)
    base = branch_config(primary, feature, BASE_KEY) or default
    kinds = ("remotes/origin",) if remote_base and ref.startswith("refs/remotes/") else ("heads", "remotes/origin")
    refs = [ref] + [found for found in (f"refs/{kind}/{base}" for kind in kinds) if has_ref(primary, found)]
    return refs, label if base == default else f"{label} and its base {base}"


def checked_out_submodules(target):
    """The paths of the submodules checked out in the worktree at target, which git worktree remove
    refuses."""
    out = []
    for line in git("ls-files", "--stage", cwd=target).splitlines():
        mode, _, rest = line.partition(" ")
        path = rest.partition("\t")[2]
        if mode == "160000" and (target / path / ".git").exists():
            out.append(path)
    return out


def removal(ws, repo, feature, task, listed, fetch=True, remote_base=False, landed=False, closed=False):
    """The Removal of repo's worktree of feature, or with task of the feature's task, a peer
    included; None where the folder holds none. listed: the Listed of each worktree of repo;
    fetch: fetch origin before a feature's test; remote_base: as for landed_refs; landed: the
    task's change is known to sit on its feature branch, its branch's merge test skipped; closed: a
    feature whose PR closed unmerged goes with the commits that PR's head holds.
    Refuses a worktree holding another branch, uncommitted changes, a lock other than a peer's or
    checked-out submodules; a peer holding commits no branch holds; a feature whose HEAD or branch
    holds commits outside origin's default branch and its base, with closed those past its closed
    PR's head; a task whose HEAD sits outside its feature branch, a squash leaving its branch
    unmerged."""
    primary = layout.path(ws, repo)
    target = layout.path(ws, repo, feature, task)
    branch = feature if task is None else task_branch(feature, task)
    found = next((entry for entry in listed if entry.path == os.path.realpath(target)), None)
    if found is None:
        if target.exists() or target.is_symlink():
            raise Failure(f"{target} is no worktree of {repo}")
        return None
    if found.branch is not None and found.branch != branch:
        raise Failure(f"{target} has {found.branch} checked out in place of {branch}")
    present = target.is_dir()
    if found.locked and not found.peer:
        raise Failure(f"git holds {target} locked; run `git -C {shlex.quote(str(primary))} worktree unlock {shlex.quote(str(target))}`")
    if present and git("status", "--porcelain", cwd=target):
        raise Failure(uncommitted(target, "peer" if found.peer else "feature" if task is None else "task"))
    held = checked_out_submodules(target) if present else []
    if held:
        raise Failure(f"{target} holds the checked-out submodules {', '.join(held)}; run "
                      f"`git -C {shlex.quote(str(target))} submodule deinit --all`")
    if found.peer:
        if present:
            check_peer(target)
        return Removal(repo, primary, target, None, peer=True)
    if task is None and fetch and has_origin(primary):
        try:
            git("fetch", "-q", "--prune", "origin", cwd=primary)
        except Failure as error:
            print(f"epc: {error}; the removal of {target} tests against the local refs")
    refs, holders = landed_refs(primary, repo, feature, task, remote_base)
    revs = [found.head] if task is not None else [found.head, f"refs/heads/{branch}"]
    revs = [rev for rev in revs if rev and has_ref(primary, rev)]
    if revs and git("rev-list", "--max-count=1", *revs, "--not", *refs, cwd=primary):
        if task is not None:
            raise Failure(f"task {task} of {repo} has yet to land: its HEAD sits outside {holders}; "
                          f"{task_fixes(task, feature)}")
        pull = closed_pull(ws, repo, branch) if closed else None
        if pull is None:
            raise Failure(f"{branch} of {repo} holds commits outside {holders}; merge them first")
        check_past(primary, target, branch, revs, pull)
        return Removal(repo, primary, target, branch, closed=pull)
    if task is not None and not landed and has_ref(primary, f"refs/heads/{branch}"):
        check_squashed(primary, repo, feature, task, branch)
    return Removal(repo, primary, target, branch)


def closed_pull(ws, repo, branch):
    """The newest PR of branch in ws's repo by a core author where it closed unmerged and none is open; None
    for none, a host failure or an origin without a provider."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return None
    try:
        return tracking.closed_pull(provider.session_of(host), own, branch)
    except provider.HostError:
        return None


def check_past(primary, target, branch, revs, pull):
    """Refuses revs, the HEAD of the worktree target and its branch, holding commits past the head of
    pull, branch's PR closed unmerged, or where the checkout of primary lacks that head."""
    if not has_ref(primary, f"{pull.sha}^{{commit}}"):
        raise Failure(f"{pull.reference}, the PR of {branch} closed unmerged, has its head {pull.sha[:12]} outside "
                      f"{primary}; run `git -C {shlex.quote(str(primary))} fetch origin pull/{pull.number}/head`")
    past = git("rev-list", *revs, "--not", pull.sha, cwd=primary).split()
    if past:
        named = shlex.quote(branch)
        raise Failure(f"{branch} holds the commits {', '.join(commit[:12] for commit in past)} past the head "
                      f"{pull.sha[:12]} of {pull.reference}, closed unmerged; open a PR for the commits, or run "
                      f"`git -C {shlex.quote(str(primary))} worktree remove {shlex.quote(str(target))}`, then "
                      f"`git -C {shlex.quote(str(primary))} branch -D {named}`")


def check_squashed(primary, repo, feature, task, branch):
    """Refuses a task branch whose changes its feature branch lacks: merging it into the feature
    yields a tree other than the feature's. A merge-tree git fails to run refuses too, leaving the
    branch's deletion to the user; git 2.39, the kit's floor, runs it."""
    run = subprocess.run(["git", "merge-tree", "--write-tree", f"refs/heads/{feature}", f"refs/heads/{branch}"],
                         cwd=primary, capture_output=True, text=True, env=config.project_env())
    if run.returncode == 1:
        raise Failure(f"the changes of task {task} conflict with {feature}; once {feature} holds the changes, run "
                      f"`git -C {shlex.quote(str(primary))} branch -D {branch}`")
    if run.returncode != 0:
        raise Failure(f"git merge-tree --write-tree {feature} {branch} exited {run.returncode} in {primary}; once "
                      f"{feature} holds the changes of task {task}, run "
                      f"`git -C {shlex.quote(str(primary))} branch -D {branch}`")
    if run.stdout.split("\n", 1)[0].strip() != git("rev-parse", f"refs/heads/{feature}^{{tree}}", cwd=primary):
        raise Failure(f"task {task} of {repo} has yet to land: {branch} holds changes outside {feature}; "
                      f"{task_fixes(task, feature)}")


def abort_fix(feature):
    """The command dropping the merge under way into feature."""
    return f"epc worktree merge --abort {shlex.quote(feature)}"


def task_fixes(task, feature):
    """The fixes of task of feature yet to land: land it, or drop it."""
    if task == MERGE_TASK:
        return f"run `epc worktree merge --continue {shlex.quote(feature)}`, or `{abort_fix(feature)}`"
    patch = layout.task_issue(task) == 0
    named = f"{task} {shlex.quote(feature)}" if patch else task
    return (f"run `{tracking.finish_command(task, feature if patch else None, tracking.MESSAGE)}`, or "
            f"`epc task cancel {named} --reason <text>`")


def open_tasks(ws, feature, listed):
    """The path of each worktree git lists under the task folders of feature, a folder deleted by
    hand included. listed: repo -> the Listed of each of its worktrees."""
    folder = os.path.realpath(ws.root / layout.TASKS / layout.branch_folder(feature)) + os.sep
    return [Path(entry.path) for repo in listed for entry in listed[repo] if entry.path.startswith(folder)]


def shown(*args, cwd, echo, env=None):
    """git's stdout; echo prints the command first, as one to run anywhere; env: variables added to
    git's environment. A failing git raises Failure with its stderr, else its stdout, where git names a
    conflict."""
    command = shlex.join(["git", "-C", str(cwd), *args])
    if echo:
        print(command)
        sys.stdout.flush()
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                         env=dict(config.project_env(), **(env or {})))
    if run.returncode != 0:
        raise Failure(f"{command}: {run.stderr.strip() or run.stdout.strip()}")
    return run.stdout.strip()


def drop(removal, echo=False):
    """Removes the worktree of removal and its branch, a peer unlocked first: a landed task's
    squash leaves its branch unmerged, so -D; git deletes its branch config with it. echo prints
    each git command."""
    if removal.peer:
        shown("worktree", "unlock", str(removal.target), cwd=removal.primary, echo=echo)
    shown("worktree", "remove", *(["--force"] if removal.force else []), str(removal.target), cwd=removal.primary,
          echo=echo)
    if removal.branch is not None and has_ref(removal.primary, f"refs/heads/{removal.branch}"):
        shown("branch", "-q", "-D", removal.branch, cwd=removal.primary, echo=echo)


def remove_all(ws, removals, rerun, echo=False):
    """Runs each removal's teardown, then drops it; a failing teardown keeps its worktree, to be
    removed by rerun. echo prints each git command. Returns the failures."""
    failed = []
    for plan in removals:
        if plan.closed is not None:
            head = git("rev-parse", f"refs/heads/{plan.branch}", cwd=plan.primary)
            print(f"epc: dropping {plan.branch} of {plan.repo} at {head}, its PR {plan.closed.reference} closed "
                  "unmerged", flush=True)
        try:
            workspace.teardown(ws, plan.repo, plan.target)
        except Failure as error:
            failed.append(f"{error}; the worktree stays: fix the failure, then run `{rerun}` again")
            continue
        try:
            drop(plan, echo)
        except Failure as error:
            failed.append(str(error))
            continue
        print(f"epc: removed the peer {plan.target}" if plan.peer else
              f"epc: removed {plan.target}" + (f" and its branch {plan.branch}" if plan.branch else ""))
        sys.stdout.flush()
    return failed


def ending(ws, repo, feature, rerun, task=None):
    """(each folder, its task or None, the Removal of each of its worktrees) ending repo's work on
    feature, its uncommitted and unlanded work dropped: each task folder holding a worktree of repo
    besides a peer, peers included, and repo's feature worktree,
    with the feature folder's peers where no other repo's feature worktree stays there; with task,
    the task folder of task alone. Refuses a worktree of repo, or one of those task folders besides
    a peer, holding another branch than its own; rerun names the command to run again."""
    primaries = {name: layout.path(ws, name) for name in ws.repos if (layout.path(ws, name) / ".git").is_dir()}
    for primary in primaries.values():
        git("worktree", "prune", cwd=primary)
    listed = {name: worktrees(primary) for name, primary in primaries.items()}
    refusals = []

    def held(name, task):
        """The Removal of name's worktree in the feature folder, or with task its task folder."""
        target = layout.path(ws, name, feature, task)
        found = next((entry for entry in listed[name] if entry.path == os.path.realpath(target)), None)
        if found is None:
            return None
        if found.peer:
            return Removal(name, primaries[name], target, None, peer=True, force=True)
        branch = feature if task is None else task_branch(feature, task)
        if found.branch not in (None, branch) and (name == repo or task is not None):
            switch = f"`git -C {shlex.quote(str(target))} switch {branch}`"
            who = f"run {switch}, then" if task is not None else f"the user runs {switch}; then run"
            refusals.append(f"{target} has {found.branch} checked out in place of {branch}; {who} `{rerun}`")
        return Removal(name, primaries[name], target, found.branch, force=True)

    prefix = os.path.realpath(ws.root / layout.TASKS / layout.branch_folder(feature)) + os.sep
    tasks = [] if task is None else [task]
    for entry in listed.get(repo, []) if task is None else []:
        name = Path(entry.path).parent.name
        name = folder_task(name) or name
        if not entry.peer and entry.path.startswith(prefix) and name not in tasks:
            tasks.append(name)
    folders = [(layout.path(ws, repo, feature, held_task).parent, held_task,
                [found for found in (held(name, held_task) for name in listed) if found]) for held_task in tasks]
    if task is None:
        in_feature = [found for found in (held(name, None) for name in listed) if found]
        stays = any(not found.peer and found.repo != repo for found in in_feature)
        folders.append((layout.path(ws, repo, feature).parent, None,
                        [found for found in in_feature if found.repo == repo or not stays]))
    if refusals:
        raise Failure("; ".join(refusals))
    return folders


def end(ws, repo, feature, folders, rerun, branches=None):
    """Runs the removals of folders, ending's result, each after its teardown, then deletes branches
    of repo (default: its task branches of feature and its feature branch), each not checked out. A
    task folder's peers go first; a failing teardown keeps its worktree, and a peer kept keeps its
    task folder's other worktrees, so rerun finds the folder. Returns the failures."""
    failed = []
    for folder, held, removals in folders:
        if held is None:
            failed += remove_all(ws, removals, rerun)
        else:
            kept = remove_all(ws, [removal for removal in removals if removal.peer], rerun)
            failed += kept or remove_all(ws, [removal for removal in removals if not removal.peer], rerun)
        remove_empty(folder, ws.root)
    primary = layout.path(ws, repo)
    for branch in ended_branches(primary, feature) if branches is None else branches:
        if has_ref(primary, f"refs/heads/{branch}") and not checked_out(primary, branch):
            try:
                shown("branch", "-q", "-D", branch, cwd=primary, echo=False)
            except Failure as error:
                failed.append(str(error))
    return failed


def ended_branches(primary, feature):
    """The task branches of feature and feature, of the repo of primary, end deletes by default."""
    return git("for-each-ref", "--format=%(refname:lstrip=2)", f"refs/heads/{task_branch(feature, '')}",
               cwd=primary).splitlines() + [feature]


def discarding(ws, repo, feature, rerun, task=None):
    """(ending's folders, the branches to delete) dropping repo's work on feature, or with task the
    task's folder and branch, uncommitted and unlanded work included. Refuses as ending does, and a
    peer or feature worktree holding uncommitted changes, the user's."""
    folders = ending(ws, repo, feature, rerun, task)
    kept = [uncommitted(found.target, "peer" if found.peer else "feature")
            for _, held, removals in folders for found in removals
            if (found.peer or held is None) and found.target.is_dir()
            and git("status", "--porcelain", cwd=found.target)]
    if kept:
        raise Failure("; ".join(kept))
    primary = layout.path(ws, repo)
    return folders, ended_branches(primary, feature) if task is None else [task_branch(feature, task)]


def discard(ws, repo, feature, dropping, rerun):
    """Prints the head of each branch of dropping, discarding's result, and of each worktree whose HEAD
    sits off its branch's head, then removes its folders and branches as end does. Returns the
    failures."""
    folders, branches = dropping
    primary = layout.path(ws, repo)
    for branch in branches:
        if has_ref(primary, f"refs/heads/{branch}"):
            print(f"epc: dropping {branch} of {repo} at {git('rev-parse', f'refs/heads/{branch}', cwd=primary)}")
    for found in (found for _, _, removals in folders for found in removals):
        if found.peer or not found.target.is_dir():
            continue
        head = git("rev-parse", "HEAD", cwd=found.target)
        ref = f"refs/heads/{found.branch}"
        if found.branch is None or not has_ref(found.primary, ref) or git("rev-parse", ref, cwd=found.primary) != head:
            print(f"epc: dropping the HEAD of {found.target} at {head}")
    sys.stdout.flush()
    return end(ws, repo, feature, folders, rerun, branches)


def remove_empty(folder, root):
    """Removes folder and each folder above it below root, while each is empty."""
    for found in (folder, *folder.parents):
        if found == root or root not in found.parents:
            return
        try:
            found.rmdir()
        except OSError:
            return


def remove(names, cwd=None):
    """Removes the feature worktrees of each branch of names in each repo, or the task folder of the
    one task names gives, its branch read from the task's one task folder, a patch's given after it:
    runs each one's teardown, then removes it, its branch and the folders left empty; a task yet to
    land has its line set back to Planned (replan). Every refusal, of every branch, comes before any
    worktree is removed; a failing teardown keeps its worktree and exits 1."""
    ws = load(cwd)
    task = names[0] if TASK.fullmatch(names[0]) else None
    patch = task is not None and layout.task_issue(task) == 0
    if any(TASK.fullmatch(name) for name in names[1:]) or task is not None and len(names) > (2 if patch else 1):
        raise Failure("a call names feature branches or one task: run `epc worktree remove <branch>...`, or "
                      "`epc worktree remove <task>`, a patch's <repo>#0.1 followed by its branch")
    if task is None:
        return remove_folders(ws, names, closed=True)
    repo = task_repo_named(ws, task)
    if len(names) > 1:
        return remove_folders(ws, names[1:], task)
    if patch:
        return remove_folders(ws, [task_feature(ws, repo, task, f"epc worktree remove {task} <branch>",
                                                "nothing to remove")], task)
    found = task_features(ws, repo, task)
    if not found:
        raise Failure(f"no task folder holds {task}; nothing to remove")
    if len(found) > 1:
        raise Failure(f"task folders of {task} sit on the branches {', '.join(found)}; run "
                      f"`git -C {shlex.quote(str(layout.path(ws, repo)))} worktree remove <folder>` on each stale one")
    landed = landed_commit(ws, repo, found[0], task)
    remove_folders(ws, found, task)
    if landed is None:
        replan(ws, repo, found[0], task)
    return 0


def replan(ws, repo, feature, task):
    """Sets the line of task, In progress on feature's issue in ws's repo, back to Planned, so a later
    start begins afresh; a Blocked line, and the line of a feature another bot owns, stay. A failure
    warns; tracking.Owned warns as it is."""
    if tracking.served(ws, repo)[0] is None:
        return
    reference, owner = f"{repo}#{layout.task_issue(task)}", []

    def planned(text):
        lines, newline = body.lines_of(text)
        held = tracking.task_entries(lines).get(task)
        owner[:] = [tracking.other_owner(session, text)]
        if held is None or held[2] != tracking.STARTED or held[3].startswith("Blocked by ") or owner[0]:
            return text
        lines[held[0]] = tracking.render(task, held[1], tracking.PLANNED, "Planned")
        return newline.join(lines)

    try:
        session, issue, _ = tracking.feature_issue(ws, repo, layout.task_issue(task), command=None)
        reference = issue.reference
        if session.edit_body(issue.repo, issue.number, planned):
            print(f"{reference} task {task}: Planned", flush=True)
        elif owner and owner[0]:
            print(f"epc: {reference}: task {task}'s line stays as it is: {owner[0]} owns {feature}", flush=True)
    except tracking.Owned as error:
        print(f"epc: {error}", flush=True)
    except (tracking.Unread, Failure, provider.HostError) as error:
        reason = error.reason if isinstance(error, tracking.Unread) else error
        print(f"epc: {reference}: task {task}'s line went unwritten: {reason}; its line stays as it is, so run "
              f"`epc task start {task} --take` again", flush=True)


def task_features(ws, repo, task):
    """The feature branch of each task folder holding a worktree of repo of task other than a peer,
    one deleted by hand included: the one local branch whose branch folder holds it, else the
    feature its task branch names."""
    primary, tasks = layout.path(ws, repo), os.path.realpath(ws.root / layout.TASKS)
    out = []
    for listed in worktrees(primary):
        place = Path(listed.path)
        if listed.peer or place.name != repo or place.parent.name != task_folder(task) \
                or str(place.parent.parent.parent) != tasks:
            continue
        feature = folder_branch(primary, place.parent.parent.name)
        suffix = "/" + task_folder(task)
        if feature is None and listed.branch and listed.branch.startswith("task/") and listed.branch.endswith(suffix):
            feature = listed.branch[len("task/"):-len(suffix)]
        if feature is not None and feature not in out:
            out.append(feature)
    return out


def task_feature(ws, repo, task, usage, missing=None):
    """The feature branch of the one task folder of task; refuses several, naming usage with the
    branch, and none, naming missing, else usage."""
    found = task_features(ws, repo, task)
    if not found:
        raise Failure(f"no task folder holds {task}; " + (missing or f"run `{usage}`"))
    if len(found) > 1:
        raise Failure(f"task folders of {task} sit on the branches {', '.join(found)}; run `{usage}`")
    return found[0]


def load(cwd):
    """The Workspace holding cwd (default: the current directory); refuses outside one."""
    root = layout.find_workspace(Path(cwd or Path.cwd()))
    if root is None:
        raise Failure(launcher.CONVERT)
    return config.load_workspace(root)


def folder_removals(ws, branch, task, listed, landed=False, closed=False):
    """(the folder, the Removal of each of its worktrees) of the feature folder of branch, or with
    task of its task folder; refuses with every reason a worktree stays. listed: repo -> the Listed
    of each of its worktrees; landed and closed: as for removal."""
    name = branch if task is None else task_branch(branch, task)
    folder = layout.path(ws, next(iter(ws.repos)), branch, task).parent if ws.repos else ws.root
    refusals, removals = [], []
    if task is None:
        tasks = open_tasks(ws, branch, listed)
        merging = [path for path in tasks if path.parent.name == MERGE_TASK]
        tasks = [path for path in tasks if path.parent.name != MERGE_TASK]
        if merging:
            refusals.append(f"{branch} holds a merge under way at {', '.join(map(str, merging))}; "
                            f"{task_fixes(MERGE_TASK, branch)}")
        if tasks:
            refusals.append(f"{branch} holds the task worktrees {', '.join(map(str, tasks))}; run "
                            "`epc worktree remove <task>` on each first")
    for repo in listed:
        try:
            found = removal(ws, repo, branch, task, listed[repo], landed=landed, closed=closed)
        except Failure as error:
            refusals.append(str(error))
            continue
        if found:
            removals.append(found)
    if refusals:
        raise Failure("; ".join(refusals))
    if not removals:
        raise Failure(f"{folder} holds no worktree of {name}")
    return folder, removals


def remove_folders(ws, branches, task=None, echo=False, landed=False, closed=False):
    """remove in ws; echo prints each git command; landed and closed: as for removal."""
    listed = {repo: worktrees(layout.path(ws, repo)) for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()}
    refusals, folders = [], []
    for branch in dict.fromkeys(branches):
        try:
            folders.append(folder_removals(ws, branch, task, listed, landed, closed))
        except Failure as error:
            refusals.append(str(error))
    if refusals:
        raise Failure("; ".join(refusals))
    failed = []
    for folder, removals in folders:
        failed += remove_all(ws, removals, "epc worktree remove", echo)
        remove_empty(folder, ws.root)
    if failed:
        raise Failure("; ".join(failed))
    return 0


def task_repo_named(ws, task):
    """The repo the id task names, one of ws's with its primary checkout present."""
    match = TASK.fullmatch(task)
    if match is None:
        raise Failure(f"the task {task} is outside the form {TASK_FORM}; write it like {next(iter(ws.repos), 'lib')}#1.1")
    if match["repo"] not in ws.repos:
        raise Failure(f"the task {task} names no repo of the workspace; it holds {', '.join(ws.repos) or 'none'}")
    return chosen_repos(ws, [match["repo"]], ws.root)[0]


def task_repo(ws, feature, task):
    """The repo of the task worktree in the task folder of feature: the repo the id task names, or
    for the merge task its folder's one checkout other than a peer."""
    if task != MERGE_TASK:
        repo = task_repo_named(ws, task)
        if not (layout.path(ws, repo, feature, task) / ".git").exists():
            raise Failure(f"{layout.path(ws, repo, feature, task).parent} holds no task worktree of {repo}")
        return repo
    found = [repo for repo in ws.repos
             if (layout.path(ws, repo, feature, task) / ".git").exists() and not is_peer(layout.path(ws, repo, feature, task))]
    if len(found) != 1:
        raise Failure(f"{layout.path(ws, next(iter(ws.repos)), feature, task).parent} holds no task worktree"
                      if not found else f"the task folder of {task} holds several task worktrees: {', '.join(found)}")
    return found[0]


def task_start(primary, feature, branch):
    """The commit the task branch forked from the feature branch at, as the feature's reflog holds
    it through a rewrite; else their merge base."""
    for how in (["--fork-point"], []):
        run = subprocess.run(["git", "merge-base", *how, f"refs/heads/{feature}", f"refs/heads/{branch}"],
                             cwd=primary, capture_output=True, text=True, env=config.project_env())
        if run.returncode == 0 and run.stdout.strip():
            return run.stdout.strip()
    raise Failure(f"{branch} shares no history with {feature}")


def raw(*args, cwd):
    """git's stdout, the bytes git wrote; a failing git raises Failure with its stderr."""
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=config.project_env())
    if run.returncode != 0:
        raise Failure(f"git {' '.join(args)}: {run.stderr.decode(errors='replace').strip()}")
    return run.stdout


def patch_id(cwd, diff):
    """git's stable patch ID of diff, bytes; empty for an empty diff."""
    run = subprocess.run(["git", "patch-id", "--stable"], cwd=cwd, input=diff, capture_output=True,
                         env=config.project_env())
    return run.stdout.split(b" ", 1)[0]


def in_progress(checkout, name):
    """Whether the worktree at checkout holds git's file or folder name of an operation under way."""
    return Path(git("rev-parse", "--path-format=absolute", "--git-path", name, cwd=checkout)).exists()


def restore(checkout, branch):
    """Puts the task worktree at checkout back on its branch, dropping a squash in progress."""
    if in_progress(checkout, "CHERRY_PICK_HEAD") or in_progress(checkout, "sequencer"):
        shown("cherry-pick", "--quit", cwd=checkout, echo=True)
    if in_progress(checkout, "MERGE_HEAD"):
        shown("merge", "--quit", cwd=checkout, echo=True)
    shown("reset", "-q", "--hard", cwd=checkout, echo=True)
    shown("switch", "-q", branch, cwd=checkout, echo=True)


def reapply(primary, checkout, start, branch):
    """Applies the task's net change, start..branch, to the index and worktree at checkout by a
    three-way apply."""
    print(f"{shlex.join(['git', '-C', str(primary), 'diff-tree', '-p', '--binary', start, branch])} | "
          f"{shlex.join(['git', '-C', str(checkout), 'apply', '--3way', '--index'])}")
    sys.stdout.flush()
    diff = raw("diff-tree", "-p", "--binary", start, f"refs/heads/{branch}", cwd=primary)
    run = subprocess.run(["git", "apply", "--3way", "--index"], cwd=checkout, input=diff, capture_output=True,
                         env=config.project_env())
    if run.returncode != 0:
        output = run.stderr.strip() or run.stdout.strip()
        raise Failure(f"git apply --3way --index: {output.decode(errors='replace')}")


def hook_checks(checkout):
    """Whether a commit in checkout runs the check through the pre-commit shim, core.hooksPath
    followed: the shim runs it in a checkout holding its own epicycle.json."""
    path = git("rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-commit", cwd=checkout)
    return (checkout / layout.CONFIG).is_file() and hooks.is_shim(Path(path), "pre-commit")


class CheckFailed(Failure):
    """A check that ran and failed."""


class TurnRefused(Failure):
    """A check or commit that took no check turn: epc lock refused it, or PATH holds no epc."""


class Relay:
    """The copy of the bytes of pipe, a file, to sink as they come, a last complete line held back until
    more comes or HOLD seconds pass.

    held   the line held back, b"" for none
    last   the last line read
    shown  whether last went to sink
    """

    def __init__(self, pipe, sink):
        self.pipe, self.sink = pipe, sink
        self.held, self.last, self.shown = b"", b"", False

    def write(self, data):
        self.sink.write(data)
        self.sink.flush()

    def run(self):
        """Copies to the pipe's end."""
        while True:
            fd = self.pipe.fileno()
            if not select.select([fd], [], [], HOLD if self.held else None)[0]:
                self.write(self.held)
                self.held, self.shown = b"", True
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return
            data = self.held + chunk
            lines = [line for line in data.splitlines() if line.strip()]
            if lines:
                self.last = lines[-1]
            self.held = b""
            if data.endswith(b"\n"):
                cut = data.rfind(b"\n", 0, len(data) - 1) + 1
                data, self.held = data[:cut], data[cut:]
            self.shown = not self.held.strip()
            self.write(data)


def collect(pipe, chunks):
    """Appends to chunks the bytes of pipe, a file, as they come, to its end."""
    while True:
        chunk = os.read(pipe.fileno(), 65536)
        if not chunk:
            return
        chunks.append(chunk)


def reading(pipe, target, *args):
    """(pipe, target run on a daemon thread with args)."""
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return pipe, thread


class Passing:
    """Handlers of ENDING, unignored, that pass each signal on, as ENDING maps it, to the process once it
    starts.

    process  the launcher, None until it starts
    taken    the signals taken, in order
    saved    {signal: its disposition before}
    """

    def __init__(self):
        self.process, self.taken = None, []
        self.saved = {signum: signal.getsignal(signum) for signum in ENDING}
        for signum, previous in self.saved.items():
            if previous is not signal.SIG_IGN:
                signal.signal(signum, self.pass_on)

    def pass_on(self, signum, frame):
        self.taken.append(signum)
        if self.process is not None:
            self.process.send_signal(ENDING[signum])

    def started(self, process):
        self.process = process
        for signum in self.taken:
            process.send_signal(ENDING[signum])

    def restore(self):
        for signum, previous in self.saved.items():
            signal.signal(signum, previous if previous is not None else signal.SIG_DFL)


def in_turn(shell, args, checkout, env, capture=False):
    """Runs `epc lock -- sh -c <shell> sh <args>` from checkout with env, the launcher found as epc on env's
    PATH, its stderr shown as it comes, a refusal's line held back for its failure; once the launcher exits,
    its pipes are read DRAIN seconds more at most, so a process the command leaves running holds nothing.
    A signal of ENDING passes on to the launcher as ENDING maps it, a waiting take leaving the queue, a holding
    one passing it to its command; once the launcher exits, epc exits 128 + its number.
    (its exit status, its stdout where capture, else None, the last line of its stderr, whether that line
    showed). Refuses where PATH holds no epc."""
    epc = shutil.which("epc", path=env.get("PATH", os.defpath))
    if epc is None:
        raise TurnRefused(f"epc is missing from PATH; run `{hooks.INSTALL}`")
    sys.stdout.flush()
    sys.stderr.flush()
    passing = Passing()
    try:
        process = subprocess.Popen([epc, "lock", "--", "sh", "-c", shell, "sh", *args], cwd=checkout, env=env,
                                   stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE)
        passing.started(process)
        relay, out = Relay(process.stderr, sys.stderr.buffer), []
        readers = [reading(process.stderr, relay.run)]
        if capture:
            readers.append(reading(process.stdout, collect, process.stdout, out))
        status = process.wait()
        deadline = time.monotonic() + DRAIN
        for pipe, reader in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
            if not reader.is_alive():
                pipe.close()
    finally:
        passing.restore()
    held = relay.held
    if status != TURN_REFUSED and held and not readers[0][1].is_alive():
        relay.write(held)
    if passing.taken:
        raise SystemExit(128 + passing.taken[0])
    output = b"".join(out).decode(errors="replace") if capture else None
    return status, output, relay.last.decode(errors="replace").strip(), relay.shown


def refused(what, line, seen):
    """The refusal of what, epc lock's turn refused: the launcher's line, else, where that line showed
    already, a pointer to it; else its exit status."""
    if line and seen:
        return TurnRefused(f"epc lock refused {what}: its line above")
    return TurnRefused(f"epc lock refused {what}: {line or f'exit {TURN_REFUSED}'}")


def check_in_turn(command, checkout):
    """Runs the check command from checkout in the machine's check turn, through epc lock, with the
    environment of a check. A failing check raises CheckFailed; a refusal by the lock, or PATH holding no
    epc, TurnRefused."""
    status, _, line, seen = in_turn(CHECK_SHELL, [command], checkout, config.project_env())
    if status == TURN_REFUSED:
        raise refused(f"the check `{command}`", line, seen)
    if status != 0:
        raise CheckFailed(f"the check `{command}` failed (exit {status})")


def landing_commit(checkout, args, env, turn):
    """Runs git args in checkout, printed first as shown prints it, env's variables added to git's
    environment; turn: through epc lock, git's output shown on failure alone. A failing git raises
    Failure with its output; a refusal by the lock TurnRefused."""
    if not turn:
        return shown(*args, cwd=checkout, echo=True, env=env)
    command = shlex.join(["git", "-C", str(checkout), *args])
    print(command)
    status, out, line, seen = in_turn(COMMIT_SHELL, ["git", *args], checkout, dict(config.project_env(), **env),
                                      capture=True)
    if status == TURN_REFUSED:
        raise refused("the commit", line, seen)
    if status != 0:
        raise Failure(f"{command}: {out.strip()}")
    return out.strip()


def run_check(ws, repo, checkout, always=False, kind="commit"):
    """Runs the check.<kind>, commit or merge, of the checkout of repo at checkout in the machine's check
    turn where the commit's pre-commit hook leaves it out, or always; warns where it holds no check. A
    failing check raises CheckFailed. Returns whether the commit's hook runs the check in its place, the
    commit then taking the turn."""
    try:
        command = getattr(config.checkout_commands(ws, repo, checkout), f"check_{kind}")
    except config.ConfigError as error:
        raise Failure(f"cannot read the {layout.CONFIG} of {checkout}: {error}") from None
    if command is None:
        config.warn_no_check("epc", repo, checkout)
        return False
    if not always and hook_checks(checkout):
        return True
    print(f"epc: running the check `{command}` in {checkout}")
    check_in_turn(command, checkout)
    return False


def build(ws, repo, primary, checkout, feature, branch, paragraphs, writer):
    """Commits the task branch's change in the task worktree at checkout, detached at the
    feature's head: by git merge --squash where the feature holds the task's start, else by a
    three-way apply of the task's net change. Refuses a result whose change differs from the
    task's, then one its check fails. paragraphs: the commit message's; writer: the Writer naming its
    author. Returns the commit."""
    start = task_start(primary, feature, branch)
    shown("switch", "-q", "--detach", feature, cwd=checkout, echo=True)
    if is_ancestor(primary, start, f"refs/heads/{feature}"):
        shown("merge", "-q", "--squash", branch, cwd=checkout, echo=True)
    else:
        reapply(primary, checkout, start, branch)
    wanted = patch_id(primary, raw("diff-tree", "-p", "-U0", "--binary", start, f"refs/heads/{branch}", cwd=primary))
    if patch_id(checkout, raw("diff-index", "-p", "-U0", "--binary", "--cached", "HEAD", cwd=checkout)) != wanted:
        raise Failure(f"the change {branch} makes on {feature} differs from the task's own, "
                      f"{start[:12]}..{branch}")
    turn = run_check(ws, repo, checkout)
    landing_commit(checkout, ["commit", "-q", *(arg for text in paragraphs for arg in ("-m", text))],
                   writer.author_env(), turn)
    return git("rev-parse", "HEAD", cwd=checkout)


def is_detached(checkout):
    """Whether checkout is a worktree whose HEAD is detached."""
    if not (checkout / ".git").exists():
        return False
    run = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=checkout, capture_output=True,
                         env=config.project_env())
    return run.returncode == 1


def check_landing(repo, feature, checkout, landing_at):
    """Refuses a landing on feature of repo from the task worktree at checkout unless the feature
    worktree at landing_at holds feature, and both are clean."""
    check_feature_worktree(repo, feature, landing_at)
    if git("status", "--porcelain", cwd=checkout):
        raise Failure(uncommitted(checkout, "task"))


def check_feature_worktree(repo, feature, landing_at):
    """Refuses a feature worktree of repo at landing_at that check_feature_folder refuses, or that
    is unclean."""
    check_feature_folder(repo, feature, landing_at, shlex.join(["epc", "worktree", "add", feature, "--repo", repo]))
    if git("status", "--porcelain", cwd=landing_at):
        raise Failure(uncommitted(landing_at, "feature"))


def uncommitted(checkout, kind):
    """The refusal of checkout, a peer, feature worktree or task worktree by kind, holding uncommitted
    changes."""
    if kind == "peer":
        return f"the peer {checkout} holds uncommitted changes; the user discards the changes"
    if kind == "feature":
        return f"{checkout} holds uncommitted changes; the user moves or discards the changes"
    if kind == "task":
        return f"{checkout} holds uncommitted changes; commit or discard the changes"
    raise ValueError(f"no checkout kind {kind}")


class Writer:
    """How a landing writes. All None: the user authors its commits and its push goes to origin as
    configured.

    author   [name, email] of the agents' bot, its commits' author; its name is the bot's login
    url      the HTTPS URL on GitHub its push goes to with token; None for none
    token    the function reading the app's installation token of that repo, called at each push
    waiting  the line of a landing whose push and host steps wait: no app in an agent session
    """

    def __init__(self, author=None, url=None, token=None, waiting=None):
        self.author, self.url, self.token, self.waiting = author, url, token, waiting

    def author_env(self):
        """git's environment naming the author."""
        return {"GIT_AUTHOR_NAME": self.author[0], "GIT_AUTHOR_EMAIL": self.author[1]} if self.author else {}

    def push_env(self, cwd):
        """git's environment of the push from cwd, through GIT_CONFIG_COUNT past the entries it holds: the
        URL mapped to itself, whose full length beats a user's rule rewriting a prefix of it, and the token,
        its helper alone among the credential helpers of the URL's host, the URL's extra headers emptied.
        Refuses a push a user's rule still rewrites: one naming the full URL, which git ranks first, then one
        whose token goes unread."""
        held = config.project_env().get("GIT_CONFIG_COUNT", "")
        count = int(held) if held.isdigit() else 0
        entries = [(f"url.{self.url}.insteadOf", self.url), (f"url.{self.url}.pushInsteadOf", self.url)]
        rule = pushed_to(cwd, self.url, config_env(entries, count))[1]
        if rule:
            raise Unpushed(f"git's {rule} rewrites epc's push to {self.url}; remove that rule or narrow it off that URL")
        url = urllib.parse.urlsplit(self.url)
        host = f"{url.scheme}://{url.netloc.rpartition('@')[2]}"
        entries += [(f"credential.{host}.helper", ""), (f"credential.{host}.helper", HELPER),
                    (f"http.{self.url}.extraHeader", "")]
        try:
            token = self.token()
        except (config.ConfigError, layout.LayoutError) as error:
            raise Unpushed(f"the app's token for the push went unread: {error}") from None
        return dict(config_env(entries, count), GIT_TERMINAL_PROMPT="0", **{PUSH_TOKEN: token})


class Unpushed(Failure):
    """A push stopped before origin saw it."""


def config_env(entries, count):
    """git's environment adding entries, each (key, value), to the count entries GIT_CONFIG_COUNT holds."""
    env = {"GIT_CONFIG_COUNT": str(count + len(entries))}
    for index, (key, value) in enumerate(entries, count):
        env.update({f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value})
    return env


def pushed_to(cwd, url, env):
    """(the URL git pushes url to from cwd, env's variables added; the rule rewriting it, as
    url.<base>.pushInsteadOf or url.<base>.insteadOf, an HTTP(S) base's credentials hidden, None where
    url stays). As git ranks the rules: the longest pushInsteadOf prefix matching url, else the longest
    insteadOf one; of equal lengths, the base the config names first, then its first prefix listed."""
    run = subprocess.run(["git", "config", "-z", "--get-regexp", r"^url\..*\.(push)?insteadof$"], cwd=cwd,
                         capture_output=True, text=True, env=dict(config.project_env(), **env))
    rules = {"pushInsteadOf": {}, "insteadOf": {}}
    for key, _, prefix in (entry.partition("\n") for entry in run.stdout.split("\0") if entry):
        kind = "pushInsteadOf" if key.endswith(".pushinsteadof") else "insteadOf"
        rules[kind].setdefault(key[len("url."):-len(kind) - 1], []).append(prefix)
    for kind, bases in rules.items():
        found = [(len(prefix), -order, -place, base, prefix) for order, (base, prefixes) in enumerate(bases.items())
                 for place, prefix in enumerate(prefixes) if url.startswith(prefix)]
        if found:
            *_, base, prefix = max(found)
            target = base + url[len(prefix):]
            hidden = re.sub(r"^(https?://)[^/@]*@", r"\1<credentials>@", base)
            return target, None if target == url else f"url.{hidden}.{kind}"
    return url, None


def writer_of(ws, repo, rerun):
    """The Writer of a landing in ws's repo. Its workspace entry on GitHub: with the agents' app, its
    bot and the token of the entry's repo, read again at each push, pushing to the entry's HTTPS URL
    whatever form origin takes; without the app, the user, waiting in an agent session. Off GitHub: the
    user, pushing as configured. Refuses where the host lacks the app, its bot goes unread or the app
    gives no token, naming rerun, the command landing again."""
    host, served = tracking.served(ws, repo)
    if host is not provider.PROVIDERS[0]:
        return Writer()
    try:
        token = agent.token(served, ws.root)
    except agent.NoApp as error:
        return Writer(waiting=str(error)) if agent.in_session() else Writer()
    except agent.Missing as error:
        raise Failure(str(error)) from None
    except agent.Failure as error:
        raise Failure(f"{error}; then run `{rerun}` again") from None
    try:
        author = agent.author(ws.root, token)
    except agent.Missing as error:
        raise Failure(str(error)) from None
    except agent.Failure as error:
        raise Failure(f"the agents' bot, the landing's author, went unread: {error}; land again once it reads") \
            from None
    return Writer(author, host.git_url(served), functools.partial(agent.token, served, ws.root))


def one_line(text):
    """text's lines, blank ones dropped, joined by "; "."""
    return "; ".join(line.strip() for line in str(text).splitlines() if line.strip())


class Moved(Failure):
    """A feature branch that moved under a landing's build, locally or on origin: ref, the branch as
    named; detail, git's refusal or None."""

    def __init__(self, ref, detail=None):
        super().__init__(f"{ref} moved" + (f": {detail}" if detail else ""))
        self.ref, self.detail = ref, detail


def push_commit(ws, repo, feature, commit, writer):
    """Pushes commit to origin's feature from the feature worktree, else the primary checkout, as writer
    does: to writer's URL with its token, else to origin; origin's tracking ref and feature's upstream
    follow. With the agents' app, first refuses a feature another bot owns (check_owner). The push's
    Failure; None where it passed."""
    check_owner(ws, repo, feature, writer)
    primary, cwd = layout.path(ws, repo), layout.path(ws, repo, feature)
    cwd = cwd if cwd.is_dir() else primary
    try:
        if writer.url is None:
            shown("push", "-q", "origin", f"{commit}:refs/heads/{feature}", cwd=cwd, echo=True)
        else:
            shown("push", "-q", writer.url, f"{commit}:refs/heads/{feature}", cwd=cwd, echo=True,
                  env=writer.push_env(cwd))
            shown("update-ref", f"refs/remotes/origin/{feature}", commit, cwd=cwd, echo=True)
    except Failure as error:
        return error
    git("config", f"branch.{feature}.remote", "origin", cwd=primary)
    git("config", f"branch.{feature}.merge", f"refs/heads/{feature}", cwd=primary)
    return None


def push(ws, repo, feature, fix, writer):
    """Pushes the head of feature of ws's repo as push_commit does, where the repo has an origin; returns
    the failures, each ending in fix."""
    primary = layout.path(ws, repo)
    if not has_origin(primary):
        return []
    error = push_commit(ws, repo, feature, git("rev-parse", f"refs/heads/{feature}", cwd=primary), writer)
    return [f"{one_line(error)}; {fix}"] if error else []


def diverged(primary, feature, at):
    """The refusal of feature, its feature worktree at at or None for none, holding commits origin's
    feature lacks while origin's holds commits it lacks; the user keeps them on a branch and moves
    feature back."""
    lacked = git("rev-list", "--reverse", f"refs/heads/{feature}", "--not", f"refs/remotes/origin/{feature}",
                 cwd=primary).split()
    keep = shlex.join(["git", "-C", str(primary), "branch", f"{feature}-local", feature])
    reset = shlex.join(["git", "-C", str(at), "reset", "--keep", f"origin/{feature}"] if at is not None else
                       ["git", "-C", str(primary), "branch", "-f", feature, f"origin/{feature}"])
    return (f"{feature} and origin/{feature} diverged: {feature} holds {', '.join(c[:12] for c in lacked)}, which "
            f"origin's lacks; the user runs `{keep}` to keep them, then `{reset}` to move {feature} back; their "
            "change lands again through a task")


def follow_origin(repo, primary, feature, landing_at, rerun):
    """Fetches origin and fast-forwards feature in its feature worktree at landing_at where origin's
    feature holds it ahead; refuses a feature diverged from origin's. A branch origin lacks stays.
    rerun: the command landing again once origin answers."""
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure as error:
        raise Failure(f"{one_line(error)}; {feature} stays as it is: run `{rerun}` again once origin answers") \
            from None
    remote = behind_origin(repo, primary, feature, landing_at)
    if remote is not None:
        move_to(primary, feature, landing_at, remote)


def behind_origin(repo, primary, feature, at):
    """Origin's ref of feature where it holds the local branch ahead; None where either lacks the branch
    or the local one is level or ahead. Refuses a feature diverged from origin's, and a feature worktree
    at at, None for none, that check_feature_worktree refuses."""
    remote, local = f"refs/remotes/origin/{feature}", f"refs/heads/{feature}"
    if not has_ref(primary, remote) or not has_ref(primary, local) or is_ancestor(primary, remote, local):
        return None
    if not is_ancestor(primary, local, remote):
        raise Failure(diverged(primary, feature, at))
    if at is not None:
        check_feature_worktree(repo, feature, at)
    return remote


def move_to(primary, feature, at, remote):
    """Fast-forwards feature to remote: in its worktree at at, else, at None, in the repo of primary."""
    if at is not None:
        shown("merge", "-q", "--ff-only", remote, cwd=at, echo=True)
        return
    shown("update-ref", f"refs/heads/{feature}", git("rev-parse", remote, cwd=primary),
          git("rev-parse", f"refs/heads/{feature}", cwd=primary), cwd=primary, echo=True)


def origin_moved(primary, feature, parent):
    """Whether origin's feature, fetched again, holds commits parent, the head a refused push built on,
    lacks."""
    try:
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    except Failure:
        return False
    remote = f"refs/remotes/origin/{feature}"
    return has_ref(primary, remote) and not is_ancestor(primary, remote, parent)


def unmoved(primary, feature, landing_at, commit, error, rerun):
    """The failure of the fast-forward of feature, in its feature worktree at landing_at, to commit, which
    origin's feature holds already; rerun: the command finishing the landing."""
    held = f"{one_line(error)}; origin/{feature} holds the landing {commit[:12]}"
    if git("rev-list", "-1", f"refs/heads/{feature}", "--not", f"refs/remotes/origin/{feature}", cwd=primary):
        return f"{held}: {diverged(primary, feature, landing_at)}; then run `{rerun}`"
    return (f"{held}, and {feature} stays behind origin/{feature}: the user clears what blocks the fast-forward in "
            f"{landing_at}, then run `{rerun}`")


def check_owner(ws, repo, feature, writer):
    """Refuses, with the agents' app, a feature whose issue's Owner line names another bot than
    writer's. An unread issue warns, landing as its owner; an unread session config warns, leaving
    the outcome to the push."""
    if not writer.author:
        return
    try:
        held = tracking.owner(ws, repo, feature)
    except (config.ConfigError, layout.LayoutError) as error:
        print(f"epc: the Owner line of {feature} went unread: {error}", flush=True)
        return
    except (provider.HostError, Failure) as error:
        print(f"epc: the Owner line of {feature} went unread: {error}; landing as its owner", flush=True)
        return
    if held is not None and held.lower() != writer.author[0].lower():
        raise Failure(tracking.owned_elsewhere(held, feature))


def pushed(primary, feature, commit):
    """Whether origin's feature, as the repo of primary holds it, holds commit."""
    ref = f"refs/remotes/origin/{feature}"
    return has_ref(primary, ref) and is_ancestor(primary, commit, ref)


def unpushed(primary, feature):
    """Whether origin's feature, as the repo of primary holds it, lacks the head of feature."""
    ref = f"refs/remotes/origin/{feature}"
    return not has_ref(primary, ref) or git("rev-list", "-1", f"refs/heads/{feature}", "--not", ref, cwd=primary) != ""


def landed_commit(ws, repo, feature, task):
    """The newest commit on the first parents of feature in ws's repo, past its landing branch and base
    (landed_refs), holding the trailer Task: <task>; else, origin fetched, that commit of origin's
    feature where it makes the change of task's branch (same_change): this workspace's landing whose
    local move failed. None for none or a repo without the branch."""
    primary = layout.path(ws, repo)
    if not has_ref(primary, f"refs/heads/{feature}"):
        return None
    refs = landed_refs(primary, repo, feature, None)[0]
    found = [commit for named, commit, _ in tracking.landings(primary, refs, feature) if named == task]
    if found:
        return found[-1]
    branch, remote = task_branch(feature, task), f"refs/remotes/origin/{feature}"
    if not has_origin(primary) or not has_ref(primary, f"refs/heads/{branch}"):
        return None
    with contextlib.suppress(Failure):
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    if not has_ref(primary, remote):
        return None
    found = [commit for named, commit, _ in tracking.landings(primary, refs, feature, remote)
             if named == task and same_change(primary, feature, branch, commit)]
    return found[-1] if found else None


def same_change(primary, feature, branch, commit):
    """Whether commit, a landing on feature, makes the change the task branch makes since its fork point
    from feature, by their patch IDs."""
    try:
        start = task_start(primary, feature, branch)
    except Failure:
        return False
    wanted = patch_id(primary, raw("diff-tree", "-p", "-U0", "--binary", start, f"refs/heads/{branch}", cwd=primary))
    made = patch_id(primary, raw("diff-tree", "-p", "-U0", "--binary", f"{commit}^", commit, cwd=primary))
    return wanted != b"" and made == wanted


def land_task(ws, task, message, feature, opening=None):
    """Lands task on its feature branch as one commit with the trailer Task: <task>: takes origin's
    feature (follow_origin), builds the commit in the task worktree, refuses a feature another bot
    owns (check_owner), pushes the commit to origin's feature, fast-forwards the feature worktree to
    it, checks the task's line on the feature issue, opens the feature's PR where it has none, a
    patch's without the issue, its body as opening gives it, and removes the task folder as remove
    does. A repo without origin, or a writer waiting, lands locally. A feature that moves during the
    build, locally or on origin, takes one rebuild onto its new head. A failure puts the task worktree
    back on its branch, the feature branch unchanged, unless origin holds the landing: then the task
    worktree stays at it for the finish that removes it. Prints each git command that changes a ref, the
    index or a worktree."""
    repo = task_repo(ws, feature, task)
    primary = layout.path(ws, repo)
    checkout, landing_at = layout.path(ws, repo, feature, task), layout.path(ws, repo, feature)
    branch = task_branch(feature, task)
    rerun = tracking.finish_command(task, feature, tracking.MESSAGE, opening and tracking.SECTIONS,
                                    opening and opening.given)
    paragraphs = [message, f"Task: {task}"]
    errors = commit_message.check("\n\n".join(paragraphs)) if (checkout / layout.CONFIG).is_file() else []
    if errors:
        raise Failure(f"the commit message fails its check: {'; '.join(errors)}")
    if not has_ref(primary, f"refs/heads/{branch}"):
        raise Failure(f"{repo} holds no branch {branch}")
    check_landing(repo, feature, checkout, landing_at)
    if not git("diff", "--stat", task_start(primary, feature, branch), f"refs/heads/{branch}", cwd=primary):
        raise Failure(f"{branch} holds no changes to land")
    author = writer_of(ws, repo, rerun)
    remote = has_origin(primary) and not author.waiting
    for rebuild in (False, True):
        if remote:
            follow_origin(repo, primary, feature, landing_at, rerun)
        head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
        try:
            commit = build(ws, repo, primary, checkout, feature, branch, paragraphs, author)
        except BaseException as error:
            restore(checkout, branch)
            if isinstance(error, TurnRefused):
                raise Failure(f"{error}; {feature} stays at {head[:12]}; run `{rerun}` again") from None
            if not isinstance(error, Failure):
                raise
            raise Failure(f"{error}; {feature} stays at {head[:12]}: merge {feature} into {branch} in {checkout}, "
                          f"fix the failure there, then run `{rerun}` again") from None
        try:
            settle(ws, repo, feature, task, head, commit, remote, author, rerun)
            break
        except Moved as error:
            restore(checkout, branch)
            if rebuild:
                detail = f": {error.detail}" if error.detail else ""
                raise Failure(f"{error.ref} moved again after the rebuild{detail}; {feature} stays at "
                              f"{git('rev-parse', f'refs/heads/{feature}', cwd=primary)[:12]}, the task in "
                              f"{checkout}: run `{rerun}` again") from None
            print(f"epc: {error}; building the task again onto its new head", flush=True)
        except BaseException:
            if not pushed(primary, feature, commit):
                restore(checkout, branch)
            raise
    print(f"epc: landed task {task} on {feature} as {commit[:12]}")
    return after_landing(ws, repo, feature, task, commit, tracking.summary(message), opening,
                         not remote and has_origin(primary), True, author)


def settle(ws, repo, feature, task, head, commit, remote, writer, rerun):
    """Moves feature of ws's repo from head to commit, task's landing built on it: where remote, first
    pushes commit to origin's feature (push_commit); then fast-forwards the feature worktree to it.
    Raises Moved where feature, or origin's on a refused push, moved off head. A push refused, or stopped
    before origin (Unpushed), fails naming rerun; a fast-forward failing after the push names the command
    finishing task (unmoved)."""
    primary, landing_at = layout.path(ws, repo), layout.path(ws, repo, feature)
    if git("rev-parse", f"refs/heads/{feature}", cwd=primary) != head:
        raise Moved(feature)
    if remote:
        error = push_commit(ws, repo, feature, commit, writer)
        if isinstance(error, Unpushed):
            raise Failure(f"{one_line(error)}; {feature} and the task stay as they were: fix the failure, then run "
                          f"`{rerun}` again")
        if error and origin_moved(primary, feature, head):
            raise Moved(f"origin/{feature}", one_line(error))
        if error:
            raise Failure(f"{one_line(error)}; {feature} and the task stay as they were: once origin takes the "
                          f"push, run `{rerun}` again")
    try:
        shown("merge", "-q", "--ff-only", commit, cwd=landing_at, echo=True)
    except Failure as error:
        if not remote:
            raise Moved(feature, one_line(error)) from None
        raise Failure(unmoved(primary, feature, landing_at, commit, error, tracking.finish_command(task, feature))) \
            from None


def finish_landed(ws, repo, task, feature, commit, opening=None):
    """Finishes task of ws's repo, landed on feature as commit, landing nothing again: takes origin's
    feature (follow_origin), pushes feature where origin lacks its head, checks the task's line, opens
    the PR and removes a task folder left, a clean task worktree on its branch put at commit where
    commit makes its branch's change (same_change)."""
    primary = layout.path(ws, repo)
    print(f"epc: task {task} landed on {feature} as {commit[:12]} already")
    title = tracking.summary(git("log", "-1", "--no-show-signature", "--format=%B", commit, cwd=primary))
    rerun = tracking.finish_command(task, feature, None, opening and tracking.SECTIONS, opening and opening.given)
    writer = writer_of(ws, repo, rerun)
    if has_origin(primary) and not writer.waiting:
        follow_origin(repo, primary, feature, layout.path(ws, repo, feature), rerun)
    checkout, branch = layout.path(ws, repo, feature, task), task_branch(feature, task)
    if (checkout / ".git").exists() and git("rev-parse", "HEAD", cwd=checkout) != commit \
            and not git("status", "--porcelain", cwd=checkout) and same_change(primary, feature, branch, commit):
        shown("switch", "-q", "--detach", commit, cwd=checkout, echo=True)
    return after_landing(ws, repo, feature, task, commit, title, opening, unpushed(primary, feature), False, writer)


def after_landing(ws, repo, feature, task, commit, title, opening, pushing, built, writer):
    """Pushes feature where pushing, as writer, the landing's Writer, does, then checks the task's line
    and opens the PR (tracking.land), then removes the task folder; built: the landing was just built,
    its folder's merge test skipped. A writer waiting skips the push and the host's steps. The exit
    status; a failure raises, naming the epc task finish redoing it."""
    primary, landing_at = layout.path(ws, repo), layout.path(ws, repo, feature)
    rerun = tracking.finish_command(task, feature, None, opening and tracking.SECTIONS, opening and opening.given)
    if writer.waiting:
        held = f"{feature} stays unpushed, and its task's line and PR wait" if pushing else \
            f"the task's line and PR of {feature} wait"
        failed = [f"{held}: {writer.waiting}; then run `{rerun}` again"]
    elif pushing:
        failed = push(ws, repo, feature, f"the push of {feature} waits, its task's line and PR with the push: run `{rerun}` again",
                      writer)
    else:
        failed = []
    if not failed:
        tracking.land(ws, repo, feature, task, commit, title, opening, rerun)
    if layout.path(ws, repo, feature, task).parent.exists():
        try:
            remove_folders(ws, [feature], task, echo=True, landed=built)
        except Failure as error:
            failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0


def pull_base(ws, repo, feature):
    """The branch the open PR of feature in ws's repo, by a core author, targets; None for none
    or a host failure, which warns."""
    host, own = tracking.served(ws, repo)
    if host is None:
        return None
    try:
        session = provider.session_of(host)
        pulls = [pull for pull in session.head_pulls(own, feature, "open") if session.trusted_open(pull)]
    except provider.HostError as error:
        print(f"epc: the PR of {feature} went unread: {error}; merging its held base", flush=True)
        return None
    return pulls[-1].base if pulls else None


def merge_base_of(ws, repo, primary, feature, base):
    """(the base's branch name, its ref) to merge into feature: base, else the branch the feature's
    PR targets, else the base the branch holds, else origin's default branch."""
    base = base or pull_base(ws, repo, feature) or branch_config(primary, feature, BASE_KEY)
    return base_of(primary, repo, base) if base else default_base(primary, repo)


def merge_message(base, feature):
    """git's message of a merge of the branch base into feature."""
    return f"Merge branch '{base}' into {feature}"


def merge(feature, base=None, repos=(), resume=False, cwd=None, abort=False):
    """Takes base's new commits into feature: takes origin's feature (follow_origin), merges base with
    --no-ff in the task worktree of the task merge, checks the merge and lands it as land_merge does. A
    conflict, or a failing check, stops with the task worktree holding the merge; resume checks and
    lands the merge committed there, abort drops it (abort_merge). The merge holds no line on the
    feature issue: its commit carries no Task trailer. A feature holding base already, its head a merge
    on no ref of origin, is pushed: a landed merge's push redone. Refuses a missing or unclean feature
    worktree before the task's cut."""
    ws = load(cwd)
    if resume or abort:
        if base is not None or repos:
            raise Failure(f"--{'continue' if resume else 'abort'} takes the feature branch alone")
        if abort:
            return abort_merge(ws, feature)
        repo = task_repo(ws, feature, MERGE_TASK)
        return land_merge(ws, repo, feature, False, writer_of(ws, repo, continue_command(feature)))
    chosen = chosen_repos(ws, list(repos), cwd or Path.cwd())
    if len(chosen) > 1:
        raise Failure(f"a merge changes one repo; name one of {', '.join(chosen)}")
    repo = chosen[0]
    primary = layout.path(ws, repo)
    branch = task_branch(feature, MERGE_TASK)
    if has_ref(primary, f"refs/heads/{branch}"):
        raise Failure(f"{repo} holds {branch}, a merge under way; {task_fixes(MERGE_TASK, feature)}")
    if not has_ref(primary, f"refs/heads/{feature}"):
        raise Failure(f"{repo} holds no branch {feature}; run "
                      f"`epc worktree add {feature} --repo {repo}`")
    rerun = shlex.join(["epc", "worktree", "merge", feature, *([base] if base else []), "--repo", repo])
    author = writer_of(ws, repo, rerun)
    if has_origin(primary) and not author.waiting:
        follow_origin(repo, primary, feature, layout.path(ws, repo, feature), rerun)
    elif has_origin(primary):
        git("fetch", "-q", "--prune", "origin", cwd=primary)
    name, ref = merge_base_of(ws, repo, primary, feature, base)
    if is_ancestor(primary, ref, f"refs/heads/{feature}"):
        head = f"refs/heads/{feature}"
        merged = len(git("rev-list", "--parents", "-n", "1", head, cwd=primary).split()) == 3
        if not merged or not has_origin(primary) or not git("rev-list", "-1", head, "--not", "--remotes=origin",
                                                            cwd=primary):
            raise Failure(f"{feature} of {repo} holds {name} already; nothing to merge")
        print(f"epc: {feature} of {repo} holds {name} already; pushing {feature}")
        failed = push_merged(ws, repo, feature, name, author)
        if failed:
            raise Failure("; ".join(failed))
        return 0
    check_feature_worktree(repo, feature, layout.path(ws, repo, feature))
    failed = add_task(ws, repo, feature, MERGE_TASK)
    checkout = layout.path(ws, repo, feature, MERGE_TASK)
    if failed:
        raise Failure("; ".join(failed))
    git("config", f"branch.{branch}.{BASE_KEY}", name, cwd=primary)
    then = f"commit it in {checkout}, then run `epc worktree merge --continue {shlex.quote(feature)}`"
    message = merge_message(name, feature)
    try:
        shown("merge", "-q", "--no-ff", "--no-commit", "-m", message, ref, cwd=checkout, echo=True)
    except Failure as error:
        conflicts = git("diff", "--name-only", "--diff-filter=U", cwd=checkout).splitlines()
        if not conflicts:
            raise
        raise Failure(f"merging {name} into {feature} conflicts in {', '.join(conflicts)}; resolve the conflicts, then "
                      f"{then}; to drop the merge, run `epc worktree merge --abort {shlex.quote(feature)}`") from None
    try:
        turn = run_check(ws, repo, checkout)
        landing_commit(checkout, ["commit", "-q", "--no-edit"], author.author_env(), turn)
    except Failure as error:
        raise Failure(f"{error}; the merge stays: fix the failure, then {then}") from None
    return land_merge(ws, repo, feature, True, author)


def abort_merge(ws, feature):
    """Drops the merge under way into feature: removes the task folder of the merge, its MERGE_HEAD
    with it, and its branch in each repo holding that branch, as discard does. Refuses where none
    does. The exit status."""
    branch = task_branch(feature, MERGE_TASK)
    repos = [repo for repo in ws.repos
             if (layout.path(ws, repo) / ".git").is_dir() and has_ref(layout.path(ws, repo), f"refs/heads/{branch}")]
    if not repos:
        raise Failure(f"no merge into {feature} is under way: no repo holds {branch}")
    rerun = shlex.join(["epc", "worktree", "merge", "--abort", feature])
    dropping = [(repo, discarding(ws, repo, feature, rerun, MERGE_TASK)) for repo in repos]
    failed = [failure for repo, held in dropping for failure in discard(ws, repo, feature, held, rerun)]
    if failed:
        raise Failure("; ".join(failed))
    print(f"epc: dropped the merge into {feature}; {feature} stays as it is")
    return 0


def continue_command(feature):
    return f"epc worktree merge --continue {shlex.quote(feature)}"


def merge_redo(checkout, base, feature, ref):
    """The redo of the merge of base, at ref, in the task worktree at checkout on the head of feature."""
    redo = [["reset", "-q", "--hard", feature], ["merge", "--no-ff", "-m", merge_message(base, feature), ref]]
    return ("run `" + " && ".join(shlex.join(["git", "-C", str(checkout), *args]) for args in redo)
            + f"`, then `{continue_command(feature)}`")


def land_merge(ws, repo, feature, checked, writer):
    """Lands the task branch of the merge on feature: names the author of writer, the landing's Writer,
    on the merge commit, pushes it to origin's feature (push_commit), fast-forwards the feature worktree
    to it and removes the task folder as remove does. Where unchecked, takes origin's feature first
    (follow_origin); a merge commit holding the base that feature holds then finishes, removing the task
    folder. Refuses unless the branch holds one merge commit on the head of feature whose second parent
    sits on the merged base, then one whose check fails; checked: the merge's check already ran. A push
    refused where origin's feature moved takes origin's and names the redo; any refusal keeps the task
    folder. A repo without origin, or a writer waiting, lands locally (push_merged)."""
    primary = layout.path(ws, repo)
    checkout, landing_at = layout.path(ws, repo, feature, MERGE_TASK), layout.path(ws, repo, feature)
    branch = task_branch(feature, MERGE_TASK)
    if in_progress(checkout, "MERGE_HEAD"):
        raise Failure(f"{checkout} holds a merge under way; resolve the merge, then run "
                      f"`git -C {shlex.quote(str(checkout))} commit --no-edit`")
    check_landing(repo, feature, checkout, landing_at)
    base = branch_config(primary, branch, BASE_KEY)
    if base is None:
        raise Failure(f"{branch} of {repo} names no merged base; run "
                      f"`epc worktree merge --abort {shlex.quote(feature)}`")
    ref = base_of(primary, repo, base)[1]
    remote = has_origin(primary) and not writer.waiting
    if remote and not checked:
        follow_origin(repo, primary, feature, landing_at, continue_command(feature))
    held = git("rev-list", "--parents", "-n", "1", f"refs/heads/{branch}", cwd=primary).split()
    if len(held) == 3 and is_ancestor(primary, ref, held[0]) and is_ancestor(primary, held[0], f"refs/heads/{feature}"):
        print(f"epc: the merge of {base} landed on {feature} as {held[0][:12]} already")
        remove_folders(ws, [feature], MERGE_TASK, echo=True, landed=True)
        return 0
    commits = git("rev-list", "--first-parent", f"refs/heads/{feature}..refs/heads/{branch}", cwd=primary).splitlines()
    merged = commits[-1] if commits else None
    parents = git("rev-list", "--parents", "-n", "1", merged, cwd=primary).split()[1:] if merged else []
    feature_head = git("rev-parse", f"refs/heads/{feature}", cwd=primary)
    if len(parents) != 2 or parents[0] != feature_head or not is_ancestor(primary, parents[1], ref):
        raise Failure(f"{branch} holds no merge of {base} on the head of {feature}; "
                      + merge_redo(checkout, base, feature, ref))
    if len(commits) > 1:
        raise Failure(f"{branch} holds {len(commits)} commits on {feature}, which takes the merge commit alone; run "
                      f"`git -C {shlex.quote(str(checkout))} reset --soft {merged[:12]} && "
                      f"git -C {shlex.quote(str(checkout))} commit --amend --no-edit`")
    commit = commits[0]
    if not checked:
        try:
            run_check(ws, repo, checkout, always=True)
        except Failure as error:
            raise Failure(f"{error}; {feature} stays as it is: fix it in {checkout}, then run "
                          f"`git -C {shlex.quote(str(checkout))} add -A && git -C {shlex.quote(str(checkout))} commit --amend --no-edit`, then "
                          f"`epc worktree merge --continue {shlex.quote(feature)}`") from None
    commit = authored(checkout, feature, branch, commit, writer)
    if remote:
        error = push_commit(ws, repo, feature, commit, writer)
        if isinstance(error, Unpushed):
            raise Failure(f"{one_line(error)}; {feature} and the merge in {checkout} stay as they were: fix the failure, then "
                          f"run `{continue_command(feature)}` again")
        if error and origin_moved(primary, feature, feature_head):
            follow_origin(repo, primary, feature, landing_at, continue_command(feature))
            raise Failure(f"origin/{feature} moved: {one_line(error)}; the merge stays in {checkout}: "
                          + merge_redo(checkout, base, feature, ref))
        if error:
            raise Failure(f"{one_line(error)}; {feature} and the merge in {checkout} stay as they were: once origin "
                          f"takes the push, run `{continue_command(feature)}` again")
    try:
        shown("merge", "-q", "--ff-only", commit, cwd=landing_at, echo=True)
    except Failure as error:
        if not remote:
            raise
        raise Failure(unmoved(primary, feature, landing_at, commit, error, continue_command(feature))) from None
    print(f"epc: landed the merge of {base} on {feature} as {commit[:12]}")
    failed = [] if remote else push_merged(ws, repo, feature, base, writer)
    try:
        remove_folders(ws, [feature], MERGE_TASK, echo=True, landed=True)
    except Failure as error:
        failed.append(str(error))
    if failed:
        raise Failure("; ".join(failed))
    return 0


def push_merged(ws, repo, feature, base, writer):
    """Pushes feature of ws's repo, holding its merge of base, as writer does; the failures, each
    naming the epc worktree merge that pushes it."""
    rerun = shlex.join(["epc", "worktree", "merge", feature, base, "--repo", repo])
    if writer.waiting:
        return [f"{feature} stays unpushed: {writer.waiting}; then run `{rerun}`"]
    return push(ws, repo, feature, f"run `{rerun}`", writer)


def authored(checkout, feature, branch, commit, writer):
    """The commit of branch, the merge into feature checked out at checkout, naming writer's author:
    commit where it does or writer names none, else its copy by git commit-tree, its tree, parents,
    message and encoding kept, signed where commit.gpgSign holds, branch moved to it. Refuses a merge
    holding a mergetag header, which the copy drops."""
    held = git("log", "-1", "--format=%an%x00%ae", commit, cwd=checkout).split("\0")
    if not writer.author or held == writer.author:
        return commit
    head, message = raw("cat-file", "commit", commit, cwd=checkout).split(b"\n\n", 1)
    fields = {header.split(b" ", 1)[0]: header for header in re.split(rb"\n(?! )", head)}
    parents = git("rev-list", "--parents", "-n", "1", commit, cwd=checkout).split()[1:]
    if b"mergetag" in fields:
        raise Failure(f"{branch} merges a signed tag, whose mergetag header the bot's copy drops; run "
                      f"`git -C {shlex.quote(str(checkout))} reset -q --hard {parents[0][:12]} && git -C {shlex.quote(str(checkout))} merge --no-ff "
                      f"{parents[1][:12]}`, then `epc worktree merge --continue {shlex.quote(feature)}`")
    env = dict(config.project_env(), **writer.author_env())
    signing = subprocess.run(["git", "config", "--type=bool", "commit.gpgSign"], cwd=checkout, capture_output=True,
                             text=True, env=env).stdout.strip() == "true"
    encoding = fields.get(b"encoding", b"encoding ")[len(b"encoding "):].decode()
    command = ["git", *(["-c", f"i18n.commitEncoding={encoding}"] if encoding else []), "commit-tree",
               *(["-S"] if signing else []), f"{commit}^{{tree}}",
               *(arg for parent in parents for arg in ("-p", parent))]
    run = subprocess.run(command, cwd=checkout, input=message, capture_output=True, env=env)
    if run.returncode != 0:
        raise Failure(f"{shlex.join(command)}: {run.stderr.decode(errors='replace').strip()}")
    made = run.stdout.decode().strip()
    shown("update-ref", f"refs/heads/{branch}", made, commit, cwd=checkout, echo=True)
    return made


def check(feature, repos=(), cwd=None):
    """Runs check.merge in the feature worktree of feature in each repo named, else in each repo
    holding the branch, and records the head it passed on as branch.<feature>.epc-checked. Refuses,
    before any check runs, a worktree missing, detached, off feature or holding uncommitted changes.
    A repo without a check warns and records its head. The exit status."""
    ws = load(cwd)
    if repos:
        chosen = chosen_repos(ws, list(repos), cwd or Path.cwd())
    else:
        chosen = [repo for repo in ws.repos if (layout.path(ws, repo) / ".git").is_dir()
                  and has_ref(layout.path(ws, repo), f"refs/heads/{feature}")]
    if not chosen:
        raise Failure(f"no repo holds the branch {feature}; run `epc worktree add {feature}`")
    for repo in chosen:
        fix = shlex.join(["epc", "worktree", "add", feature, "--repo", repo])
        if not has_ref(layout.path(ws, repo), f"refs/heads/{feature}"):
            raise Failure(f"{repo} holds no branch {feature}; run `{fix}`")
        check_feature_worktree(repo, feature, layout.path(ws, repo, feature))
    for repo in chosen:
        at = layout.path(ws, repo, feature)
        head = git("rev-parse", "HEAD", cwd=at)
        try:
            run_check(ws, repo, at, always=True, kind="merge")
        except CheckFailed as error:
            raise Failure(f"{error} on {head[:12]} of {feature} in {repo}, which stays unchecked; land a fix, then "
                          f"run `epc worktree check {shlex.quote(feature)}` again") from None
        except TurnRefused as error:
            raise Failure(f"{error}; {head[:12]} of {feature} in {repo} stays unchecked; run `epc worktree check "
                          f"{shlex.quote(feature)}` again") from None
        git("config", f"branch.{feature}.{CHECKED_KEY}", head, cwd=layout.path(ws, repo))
        print(f"epc: checked {feature} of {repo} at {head[:12]}")
    return 0
