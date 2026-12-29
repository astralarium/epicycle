"""The pre-commit check, and the environment of each check."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from . import config
from . import environment
from . import layout
from .git import branch_config
from .git import read_git


def joined_ref(checkout: str | Path) -> str | None:
    """The ref of the branch the checkout's work joins: a task's feature, a feature's base,
    else origin's default branch.
    None for a task whose folder names no local branch."""
    try:
        place = layout.locate(checkout)
    except layout.LayoutError:
        return None
    if place is not None and place.kind == "task":
        ref = f"refs/heads/{place.folder}"
        listed = read_git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=checkout) or ""
        return ref if place.folder and ref in listed.splitlines() else None
    if place is not None and place.kind == "feature":
        head = read_git("symbolic-ref", "-q", "HEAD", cwd=checkout)
        if head:
            branch = head.removeprefix("refs/heads/")
            base = branch_config(checkout, branch, config.BASE_KEY)
            for ref in (f"refs/remotes/origin/{base}", f"refs/heads/{base}") if base else ():
                if read_git("rev-parse", "--verify", "-q", ref, cwd=checkout) is not None:
                    return ref
    return "refs/remotes/origin/HEAD"


def check_env(kind: str, checkout: str | Path) -> dict[str, str]:
    """The environment of the check of kind, "commit", "task" or "feature", in checkout.
    Its base is the merge base of HEAD and the branch the work joins, read from local refs;
    unset where git names none.
    A commit's check is handed the index git names to the calling hook."""
    env = config.project_env()
    env[environment.CHECK_KIND.name] = kind
    env.pop(environment.CHECK_BASE.name, None)
    env.pop(environment.CHECK_INDEX.name, None)
    index = environment.GIT_INDEX_FILE.read()
    if kind == "commit" and index:
        # git names it relative to the hook's folder or absolutely, by the form of the commit
        env[environment.CHECK_INDEX.name] = os.path.abspath(index)
    ref = joined_ref(checkout)
    base = read_git("merge-base", "HEAD", ref, cwd=checkout) if ref else None
    if base:
        env[environment.CHECK_BASE.name] = base
    return env


def run() -> int:
    try:
        root = config.checkout_root()
        cfg = config.load(root)
    except config.ConfigError as error:
        print(f"pre-commit: {error}", file=sys.stderr)
        return 1
    if cfg.check_commit is None:
        return 0
    status = subprocess.run(
        cfg.check_commit, shell=True, cwd=root, env=check_env("commit", root)
    ).returncode
    if status != 0:
        print(f"pre-commit: the check `{cfg.check_commit}` failed (exit {status})", file=sys.stderr)
        return 1
    return 0
