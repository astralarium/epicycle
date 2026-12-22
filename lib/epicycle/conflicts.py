"""Judges merges by git merge-tree, with no branch, index or worktree changed."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import config
from .workspace import Failure
from .workspace import git

OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OURS = "ours"


def merge_tree(primary: str | Path, ours: str, theirs: str) -> tuple[str, list[str]]:
    """(the tree git merges ours and theirs to, the paths it conflicts in, none for a clean merge).
    A git error, which exits 1 as a conflict does but writes no tree, raises Failure."""
    args = ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", ours, theirs]
    run = subprocess.run(
        ["git", *args], cwd=primary, capture_output=True, text=True, env=config.project_env()
    )
    tree, *names = run.stdout.split("\0")
    if run.returncode not in (0, 1) or not OID.fullmatch(tree):
        said = run.stderr.strip().split("\n", 1)[0] or f"exit {run.returncode}"
        raise Failure(f"git {' '.join(['merge-tree', '--write-tree', ours, theirs])}: {said}")
    return tree, list(dict.fromkeys(name for name in names if name)) if run.returncode else []


def steps_clean(primary: str | Path, head: str, steps: list[tuple[str, str | None]]) -> list[str]:
    """The paths the first conflicting step conflicts in, none for a clean list.
    steps: (commit, strategy) pairs, strategy OURS or None, merged in order.
    Each step merges into a commit object of the steps before it;
    an OURS step keeps its first parent's tree."""
    current = head
    for at, (theirs, strategy) in enumerate(steps):
        if strategy == OURS:
            tree = git("rev-parse", f"{current}^{{tree}}", cwd=primary)
        else:
            tree, paths = merge_tree(primary, current, theirs)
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
