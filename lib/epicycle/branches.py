"""A repo's branches: a ref's presence, origin's default branch, a task's branch."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

from . import config
from . import hooks
from .layout import task_folder
from .workspace import Failure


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
