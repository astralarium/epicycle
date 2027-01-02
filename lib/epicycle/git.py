"""git as the kit runs it: a command, a repo's refs and branch config, and judged merges."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from . import config
from . import environment
from . import layout
from .layout import task_folder

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence

OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The seconds before each further run of a git command that met another process's lock.
LOCK_WAITS = (0.05, 0.1, 0.2, 0.4, 0.8)
# The limit of each git command named here, in seconds of wall-clock time.
# git resumes no fetch that is ended, so a fetch has as long as a push.
SECONDS = {"fetch": 1800, "ls-remote": 300, "push": 1800}
# Ends a transfer over HTTP that moves under a byte a second for a minute;
# a command that asks no remote ignores them.
LIMITS = ("-c", "http.lowSpeedLimit=1", "-c", "http.lowSpeedTime=60")
# Override the user's settings that change what epc reads and what a fetch asks.
SETTINGS = ("-c", "log.showSignature=false", "-c", "fetch.recurseSubmodules=false")
# git's words for a lock another process holds, with the path of the lock or of the config.
HELD = re.compile(r"(?:Unable to create '(.*\.lock)'|could not lock config file (.*)): File exists")

# The git commands that answer with a remote's URL.
URL_READS = (("remote", "get-url"), ("ls-remote", "--get-url"))


class Failure(Exception):
    """The message is the user-facing reason; the command exits 1."""


def one_line(text: str) -> str:
    """text without git's hints, its other lines joined."""
    lines = (line.strip() for line in text.splitlines() if not line.startswith("hint:"))
    return "; ".join(filter(None, lines))


def english(env: dict[str, str]) -> dict[str, str]:
    """env with git's messages untranslated and the rest of its locale kept."""
    every = env.get("LC_ALL")
    if every:
        env = {name: value for name, value in env.items() if not name.startswith("LC_")}
        env["LANG"] = every
    return {**env, "LC_MESSAGES": "C"}


def met_lock(args: Sequence[str], cwd: str | Path, env: dict[str, str], said: str) -> bool:
    """Whether the git that failed saying said met a held lock inside its repo's git folder,
    or, for a fetch, a ref that another process moved.
    Never for commit and push, whose hooks would run again."""
    if args[0] in ("commit", "push"):
        return False
    if args[0] == "fetch" and "cannot lock ref " in said:
        return True
    paths = [lock or held for lock, held in HELD.findall(said)]
    if not paths:
        return False
    command = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
    run = subprocess.run(command, cwd=cwd, capture_output=True, text=True, env=env)
    folder = Path(run.stdout.strip()).resolve()
    return run.returncode == 0 and any(
        folder in Path(cwd, path).resolve().parents for path in paths
    )


def prepared(
    args: Sequence[str], env: dict[str, str] | None = None
) -> tuple[list[str], dict[str, str]]:
    """(git's command line, its environment) for args, with what every git of epc's gets.
    env: variables added to the environment."""
    env = english({**config.project_env(), **(env or {})})
    env["GIT_OPTIONAL_LOCKS"] = "0"
    if environment.agent_session():
        env["GIT_TERMINAL_PROMPT"] = "0"
    return ["git", *LIMITS, *SETTINGS, *args], env


def run_git(
    args: Sequence[str],
    cwd: str | Path,
    env: dict[str, str] | None = None,
    errors: str = "surrogateescape",
    limited: bool | float = True,
) -> subprocess.CompletedProcess[str]:
    """Runs git, again after each of LOCK_WAITS while it fails as met_lock says.
    env: variables added to git's environment; errors: as for open.
    limited: True ends a command of SECONDS past its limit, unless it is one of URL_READS;
    a number ends any command past that many seconds, False none.
    An ended command raises Failure.
    A fetch of all of origin or upstream moves that remote's HEAD with the remote's.
    A run that fails otherwise after a lock may only refuse what the run before it half did,
    so its stderr starts with that run's.
    The URLs of its stderr, and one git was asked for, come without their user part.
    An interrupt ends a command with a limit, and waits for any other,
    since git clears a half-made worktree before it ends.
    ls-remote fails where it would ask for a password, unless env says otherwise;
    in an agent's session every command does."""
    follow: tuple[str, ...] = ()
    if args[0] == "fetch" and args[-1] in ("origin", config.UPSTREAM):
        follow = ("-c", f"remote.{args[-1]}.followRemoteHEAD=always")
    quiet = {"GIT_TERMINAL_PROMPT": "0"} if args[0] == "ls-remote" else {}
    command, env = prepared((*follow, *args), {**quiet, **(env or {})})
    url_read, met = tuple(args[:2]) in URL_READS, ""
    seconds = limited or None
    if limited is True:
        seconds = None if url_read else SECONDS.get(args[0])
    started = command
    if seconds:
        # turn imports this module.
        from .turn import MAP
        from .turn import PYTHON

        # MAP ends every process below git too, so none keeps the pipes open.
        started = [PYTHON, "-I", "-c", MAP, *command]
    for wait in (*LOCK_WAITS, None):
        run = subprocess.Popen(
            started,
            cwd=cwd,
            stdin=subprocess.DEVNULL if args[0] == "ls-remote" else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors=errors,
            env=env,
        )
        try:
            out, err = run.communicate(timeout=seconds)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as stopped:
            if not seconds:
                run.communicate()
                raise
            run.terminate()
            run.wait()
            # A process that left git's tree may hold the pipes: do not read them to their end.
            for pipe in (run.stdout, run.stderr):
                if pipe:
                    pipe.close()
            if isinstance(stopped, KeyboardInterrupt):
                raise
            why = f"git {' '.join(args)}: not done after {seconds} seconds"
            if args[0] == "fetch":
                why += f"; run `{shlex.join(['git', '-C', str(cwd), *args])}`"
            raise Failure(layout.bare_text(why)) from None
        locked = run.returncode != 0 and met_lock(args, cwd, env, err)
        if not locked or wait is None:
            break
        met = err
        time.sleep(wait)
    if err and not locked:
        err = met + err
    if url_read:
        out = layout.bare_url(out)
    return subprocess.CompletedProcess(command, run.returncode, out, layout.bare_text(err))


def git(
    *args: str, cwd: str | Path, env: dict[str, str] | None = None, limited: bool | float = True
) -> str:
    """git's stdout; a failing git raises Failure with its stderr.
    env, limited: as for run_git."""
    run = run_git(args, cwd, env, limited=limited)
    if run.returncode != 0:
        command = " ".join(map(layout.bare_url, args))
        raise Failure(f"git {command}: {one_line(run.stderr)}")
    return run.stdout.strip()


def read_git(*args: str, cwd: str | Path) -> str | None:
    run = run_git(args, cwd)
    return run.stdout.strip() if run.returncode == 0 else None


def shown(
    *args: str,
    cwd: str | Path,
    echo: bool,
    env: dict[str, str] | None = None,
) -> str:
    """echo: prints the command first, as one to run anywhere.
    env: as for run_git.
    A failing git raises Failure with its stderr, else its stdout, where git names a conflict."""
    command = shlex.join(["git", "-C", str(cwd), *args])
    if echo:
        print(command)
        sys.stdout.flush()
    run = run_git(args, cwd, env, errors="replace")
    if run.returncode != 0:
        raise Failure(f"{command}: {one_line(run.stderr) or one_line(run.stdout)}")
    return run.stdout.strip()


def uncommitted_lines(checkout: str | Path) -> tuple[str, ...]:
    """What checkout holds uncommitted, ignored files aside: a line of git status for each file,
    or for each submodule holding such files,
    whatever the config of the user or a submodule hides."""
    shown = ("-c", "status.showUntrackedFiles=all", "-c", "diff.ignoreSubmodules=none")
    args = (*shown, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    run = run_git(args, checkout)
    if run.returncode != 0:
        raise Failure(f"git {' '.join(args)}: {one_line(run.stderr)}")
    return tuple(run.stdout.splitlines())


class WorktreeEntry(NamedTuple):
    """A worktree as `git worktree list` gives it.

    path    where git records it
    branch  its branch; None where detached
    head    its HEAD commit; None for a bare repo
    lock    the lock's reason, "" for a lock without one; None where unlocked
    """

    path: str
    branch: str | None
    head: str | None
    lock: str | None


def worktree_entries(checkout: str | Path) -> list[WorktreeEntry]:
    """Every worktree of the repo of checkout, the primary one and one whose folder is gone too."""
    run = run_git(["worktree", "list", "--porcelain", "-z"], checkout)
    if run.returncode != 0:
        raise Failure(f"cannot list the worktrees of {checkout}: {one_line(run.stderr)}")
    out, fields = [], {}
    # An empty field ends each worktree's.
    for field in run.stdout.split("\0"):
        if field:
            key, _, value = field.partition(" ")
            fields[key] = value
        elif fields:
            branch = fields.get("branch")
            out.append(
                WorktreeEntry(
                    fields["worktree"],
                    None if branch is None else branch.removeprefix("refs/heads/"),
                    fields.get("HEAD"),
                    fields.get("locked"),
                )
            )
            fields = {}
    return out


def same_files(primary: Path, checked: str | None, head: str | None) -> bool:
    """Whether checked is head or a commit holding its files; False where git lacks checked."""
    if not checked:
        return False
    if checked == head:
        return True
    trees = [
        read_git("rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}", cwd=primary)
        for commit in (checked, head)
    ]
    return trees[0] is not None and trees[0] == trees[1]


def branch_config(primary: str | Path, branch: str, key: str) -> str | None:
    """None where unset."""
    return read_git("config", "--get", f"branch.{branch}.{key}", cwd=primary)


def task_branch(feature: str, task: str) -> str:
    return f"task/{feature}/{task_folder(task)}"


def has_ref(primary: str | Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=primary,
            capture_output=True,
            env=config.project_env(),
        ).returncode
        == 0
    )


def has_origin(primary: str | Path) -> bool:
    return (
        subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=primary,
            capture_output=True,
            env=config.project_env(),
        ).returncode
        == 0
    )


def is_ancestor(primary: str | Path, older: str, newer: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", older, newer],
            cwd=primary,
            capture_output=True,
            env=config.project_env(),
        ).returncode
        == 0
    )


def is_bare(gitdir: str | Path) -> bool:
    """Whether core.bare is true in the repo of gitdir, read through git,
    so a config.worktree under extensions.worktreeConfig counts;
    False where gitdir holds no repo."""
    run = subprocess.run(
        ["git", f"--git-dir={gitdir}", "config", "--type=bool", "--get", "core.bare"],
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    return run.returncode == 0 and run.stdout.strip() == "true"


def has_commit(primary: Path, ref: str) -> bool:
    return has_ref(primary, f"{ref}^{{commit}}")


def stale_base(
    primary: str | Path,
    head: str,
    base: str,
    recorded: str,
    *,
    env: dict[str, str] | None = None,
) -> bool:
    """Whether head's merge base with origin's base differs from its merge base with recorded,
    the base commit the host holds for a PR.
    False where the primary lacks a commit."""
    found = []
    for ref in (f"refs/remotes/origin/{base}", recorded):
        run = subprocess.run(
            ["git", "merge-base", head, ref],
            cwd=primary,
            capture_output=True,
            text=True,
            env=dict(config.project_env(), **(env or {})),
        )
        if run.returncode != 0:
            return False
        found.append(run.stdout.strip())
    return found[0] != found[1]


def symref_target(output: str) -> str | None:
    for line in output.splitlines():
        match = re.fullmatch(r"ref: refs/heads/(\S+)\s+HEAD", line.strip())
        if match:
            return match.group(1)
    return None


def default_branch(
    remote: str,
    url: str | None = None,
    *,
    cwd: str | Path,
    required: bool = False,
    env: dict[str, str] | None = None,
    ask: bool = True,
) -> str | None:
    """The remote's default branch: refs/remotes/<remote>/HEAD, else the remote's own HEAD,
    asked at url; None when neither names one, or where the remote cannot be read.
    ask=False reads refs/remotes/<remote>/HEAD alone.
    required: a remote that cannot be read raises Failure instead. env: as for run_git."""
    prefix = f"refs/remotes/{remote}/"
    local = read_git("symbolic-ref", "--quiet", f"{prefix}HEAD", cwd=cwd)
    if local and local.startswith(prefix):
        return local[len(prefix) :]
    if not ask:
        return None
    try:
        return symref_target(ls_remote(cwd, "--symref", url or remote, "HEAD", env=env))
    except Failure:
        if required:
            raise
        return None


def default_base(primary: str | Path, repo: str) -> tuple[str, str]:
    """(origin's default branch, its ref) in the checkout at primary."""
    found = default_branch("origin", cwd=primary)
    if not found:
        raise Failure(
            f"cannot read the default branch of the origin of {primary}; run "
            f"`git -C {shlex.quote(str(primary))} remote set-head origin --auto`"
        )
    if not has_ref(primary, f"refs/remotes/origin/{found}"):
        raise Failure(f"the origin of {repo} has no branch {found}, its default branch")
    return found, f"refs/remotes/origin/{found}"


def ls_remote(primary: str | Path, *args: str, env: dict[str, str] | None = None) -> str:
    return git("ls-remote", *args, cwd=primary, env=env)


def merge_tree(
    primary: str | Path,
    ours: str,
    theirs: str,
    *,
    base: str | None = None,
    env: dict[str, str] | None = None,
    off: Iterable[str] = (),
) -> tuple[str, list[str]]:
    """(the tree git merges ours and theirs to, the paths it conflicts in, none for a clean merge).
    The .gitattributes files that count are those of ours, not those primary has checked out.
    With merge.renormalize, `git merge` also reads those of theirs where ours has none at its root.
    With base, the merge takes its changes from base, and each of the three may be a tree.
    off: the git settings that are `false` for this merge.
    A git error, which exits 1 as a conflict does but writes no tree, raises Failure."""
    since = [f"--merge-base={base}"] if base else []
    # Unlike -c, --config-env takes a name that holds `=`.
    config = [f"--config-env={name}=EPICYCLE_OFF" for name in off]
    env = {**(env or {}), "EPICYCLE_OFF": "false"}
    args = [
        *config,
        f"--attr-source={ours}",
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        "-z",
    ]
    run = run_git([*args, *since, ours, theirs], primary, env)
    tree, *names = run.stdout.split("\0")
    if run.returncode not in (0, 1) or not OID.fullmatch(tree):
        said = one_line(run.stderr) or f"exit {run.returncode}"
        command = ["git", "merge-tree", "--write-tree", *since, ours, theirs]
        raise Failure(f"{' '.join(command)}: {said}")
    return tree, list(dict.fromkeys(name for name in names if name)) if run.returncode else []


def plain_commit(primary: str | Path, tree: str, *parents: str) -> str:
    """A commit object holding tree, by epc, on no ref."""
    return git(
        "-c",
        "user.name=epc",
        "-c",
        "user.email=epc@localhost",
        "commit-tree",
        tree,
        *(arg for parent in parents for arg in ("-p", parent)),
        "-m",
        "merge",
        cwd=primary,
    )
