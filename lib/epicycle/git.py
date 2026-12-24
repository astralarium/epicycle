"""git as the kit runs it: a command, a repo's refs and branch config, and judged merges."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from . import config
from . import hooks
from .layout import task_folder

OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OURS = "ours"


class Failure(Exception):
    """The message is the user-facing reason; the command exits 1."""


def git(*args: str, cwd: str | Path, env: dict[str, str] | None = None) -> str:
    """git's stdout; a failing git raises Failure with its stderr.
    env: variables added to git's environment.
    An interrupt waits for git, which clears a half-made worktree before it ends."""
    run = subprocess.Popen(
        ["git", *config.bare_args(cwd), *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(config.project_env(), **(env or {})),
    )
    try:
        out, err = run.communicate()
    except KeyboardInterrupt:
        run.communicate()
        raise
    if run.returncode != 0:
        raise Failure(f"git {' '.join(args)}: {err.strip()}")
    return out.strip()


def read_git(*args: str, cwd: str | Path) -> str | None:
    run = subprocess.run(
        ["git", *config.bare_args(cwd), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    return run.stdout.strip() if run.returncode == 0 else None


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


def default_base(primary: str | Path, repo: str) -> tuple[str, str]:
    """(origin's default branch, its ref) in the checkout at primary."""
    found = hooks.default_branch("origin", cwd=primary)
    if not found:
        raise Failure(
            f"cannot read the default branch of the origin of {primary}; run "
            f"`git -C {shlex.quote(str(primary))} remote set-head origin --auto`"
        )
    if not has_ref(primary, f"refs/remotes/origin/{found}"):
        raise Failure(f"the origin of {repo} holds no branch {found}, its default branch")
    return found, f"refs/remotes/origin/{found}"


def merge_tree(
    primary: str | Path, ours: str, theirs: str, *, env: dict[str, str] | None = None
) -> tuple[str, list[str]]:
    """(the tree git merges ours and theirs to, the paths it conflicts in, none for a clean merge).
    A git error, which exits 1 as a conflict does but writes no tree, raises Failure."""
    args = ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", ours, theirs]
    run = subprocess.run(
        ["git", *args],
        cwd=primary,
        capture_output=True,
        text=True,
        env=dict(config.project_env(), **(env or {})),
    )
    tree, *names = run.stdout.split("\0")
    if run.returncode not in (0, 1) or not OID.fullmatch(tree):
        said = run.stderr.strip().split("\n", 1)[0] or f"exit {run.returncode}"
        raise Failure(f"git {' '.join(['merge-tree', '--write-tree', ours, theirs])}: {said}")
    return tree, list(dict.fromkeys(name for name in names if name)) if run.returncode else []


def steps_clean(
    primary: str | Path,
    head: str,
    steps: list[tuple[str, str | None]],
    env: dict[str, str] | None = None,
) -> list[str]:
    """The paths the first conflicting step conflicts in, none for a clean list.
    steps: (commit, strategy) pairs, strategy OURS or None, merged in order.
    Each step merges into a commit object of the steps before it;
    an OURS step keeps its first parent's tree."""
    current = head
    for at, (theirs, strategy) in enumerate(steps):
        if strategy == OURS:
            tree = git("rev-parse", f"{current}^{{tree}}", cwd=primary)
        else:
            tree, paths = merge_tree(primary, current, theirs, env=env)
            if paths:
                return paths
        if at == len(steps) - 1:
            break
        current = git(
            "-c",
            "user.name=epc",
            "-c",
            "user.email=epc@localhost",
            "commit-tree",
            tree,
            "-p",
            current,
            "-p",
            theirs,
            "-m",
            "merge",
            cwd=primary,
        )
    return []
