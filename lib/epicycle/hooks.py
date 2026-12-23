"""The repo's hook shims, and the rules of the push and Git LFS hooks."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

NAMES = ("pre-commit", "commit-msg", "pre-push", "post-checkout", "post-commit", "post-merge")
# Hooks Git LFS installs; the shims replace them and pass through to git-lfs.
LFS_HOOKS = ("pre-push", "post-checkout", "post-commit", "post-merge")
INSTALL = "pipx install epicycle"
SHIM = """#!/bin/sh
# Written by epc: runs the {name} hook of the kit version the checkout pins.
command -v epc >/dev/null 2>&1 || {{ echo "{name}: epc is missing from PATH; install it: {install}" >&2; exit 1; }}
exec epc hook {name} "$@"
"""

ZERO = re.compile(r"0+")


def is_ancestor(old: str, new: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", old, new],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


LFS_ATTRIBUTE = r"^[[:space:]]*[^#[:space:]].*[[:space:]]filter=lfs([[:space:]]|$)"


def lfs_on(root: str | Path) -> bool:
    return (
        subprocess.run(
            ["git", "grep", "-q", "-E", LFS_ATTRIBUTE, "--", ":(glob)**/.gitattributes"],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def symref_target(output: str) -> str | None:
    for line in output.splitlines():
        match = re.fullmatch(r"ref: refs/heads/(\S+)\s+HEAD", line.strip())
        if match:
            return match.group(1)
    return None


def default_branch(
    remote: str, url: str | None = None, cwd: str | Path | None = None
) -> str | None:
    """The remote's default branch: refs/remotes/<remote>/HEAD, else the remote's own HEAD;
    None when neither names one.
    A cwd runs git there, the hooks' git variables aside."""
    env = config.project_env() if cwd is not None else None
    local = subprocess.run(
        ["git", "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    prefix = f"refs/remotes/{remote}/"
    if local.returncode == 0 and local.stdout.strip().startswith(prefix):
        return local.stdout.strip()[len(prefix) :]
    asked = subprocess.run(
        ["git", "ls-remote", "--symref", url or remote, "HEAD"],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return symref_target(asked.stdout) if asked.returncode == 0 else None


def push_refusals(remote: str, refs: str, default: Callable[[], str | None]) -> list[str]:
    """A reason per refused line of pre-push's stdin.
    Every ref under refs/heads/task/ is refused: task branches stay local.
    default returns the remote's default branch; called only for a push naming a branch.
    An unreadable default branch leaves none protected: the first push to an empty remote passes."""
    lines = [line for line in refs.splitlines() if line.split()]
    branches = any(
        len(line.split()) == 4 and line.split()[2].startswith("refs/heads/") for line in lines
    )
    protected = default() if branches else None
    out = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            out.append(f"cannot read pre-push input: {line}")
            continue
        local_ref, local_sha, remote_ref, remote_sha = fields
        if protected is not None and remote_ref == f"refs/heads/{protected}":
            out.append(
                f"refusing an update of {protected} on {remote}: it is the remote's default branch; "
                f"the user's override is `git push --no-verify`"
            )
        elif remote_ref.startswith("refs/heads/task/"):
            out.append(
                f"refusing {remote_ref} on {remote}: task branches stay local; run "
                "`epc task finish`"
            )
        elif ZERO.fullmatch(local_sha):
            out.append(f"refusing to delete {remote_ref} on {remote}")
        elif not ZERO.fullmatch(remote_sha) and not is_ancestor(remote_sha, local_sha):
            out.append(f"refusing a non-fast-forward update of {remote_ref} on {remote}")
    return out


def load(hook: str) -> Path:
    try:
        root = config.checkout_root()
        config.load(root)
        return root
    except config.ConfigError as error:
        raise config.ConfigError(f"{hook}: {error}")


def pre_push(args: list[str], refs: str) -> int:
    hook = "pre-push"
    try:
        root = load(hook)
    except config.ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    remote = args[0] if args else "the remote"
    url = args[1] if len(args) > 1 else None
    refusals = push_refusals(remote, refs, lambda: default_branch(remote, url))
    for reason in refusals:
        print(f"{hook}: {reason}", file=sys.stderr)
    if refusals:
        return 1
    if not lfs_on(root):
        return 0
    if not shutil.which("git-lfs"):
        print(
            f"{hook}: git-lfs is missing, so the push would leave Git LFS objects behind; install git-lfs",
            file=sys.stderr,
        )
        return 1
    if refs and not refs.endswith("\n"):
        refs += "\n"
    return subprocess.run(["git", "lfs", "pre-push", *args], input=refs, text=True).returncode


def lfs_pass_through(hook: str, args: list[str]) -> int:
    """Reads no config field, so an unknown field in epicycle.json still passes through."""
    try:
        root = config.checkout_root()
    except config.ConfigError as error:
        print(f"{hook}: {error}", file=sys.stderr)
        return 1
    if not lfs_on(root) or not shutil.which("git-lfs"):
        return 0
    return subprocess.run(["git", "lfs", hook, *args]).returncode


def shim(name: str) -> str:
    """The text is a frozen interface: every kit version writes and checks the same bytes."""
    return SHIM.format(name=name, install=INSTALL)


def is_lfs_hook(name: str, text: str) -> bool:
    lines = [
        line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")
    ]
    return (
        name in LFS_HOOKS
        and bool(lines)
        and lines[-1] == f'git lfs {name} "$@"'
        and all(line.startswith("command -v git-lfs ") for line in lines[:-1])
    )


def git_output(root: str | Path, *args: str) -> str | None:
    """stdout, None where git fails."""
    run = subprocess.run(
        ["git", *config.bare_args(root), *args],
        cwd=root,
        capture_output=True,
        text=True,
        env=config.project_env(),
    )
    return run.stdout.strip() if run.returncode == 0 else None


def hooks_dir(root: str | Path) -> Path:
    common = git_output(root, "rev-parse", "--git-common-dir")
    if not common:
        raise config.ConfigError(f"{root} is no git checkout")
    return (Path(root) / common).resolve() / "hooks"


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def is_shim(path: Path, name: str) -> bool:
    return read_text(path) == shim(name) and os.access(path, os.X_OK)


def own_hook(root: str | Path) -> Path | None:
    folder = hooks_dir(root)
    for name in NAMES:
        path = folder / name
        text = read_text(path) if path.is_file() else None
        if (
            (path.exists() or path.is_symlink())
            and text != shim(name)
            and not is_lfs_hook(name, text or "")
        ):
            return path
    return None


def turned_aside(root: str | Path, *scope: str) -> str | None:
    """The core.hooksPath git reads in root, of any scope unless one is given,
    where it turns the shims aside.
    Only an absolute path to the hooks folder leaves them on:
    a relative one names another folder in a linked worktree."""
    held = git_output(root, "config", *scope, "--get", "core.hooksPath")
    if held is None or Path(held).is_absolute() and Path(held).resolve() == hooks_dir(root):
        return None
    return held


def unset_hooks_path(root: str | Path) -> None:
    """Unsets the repo's own core.hooksPath where it turns the shims aside, printing its value."""
    held = turned_aside(root, "--local")
    if held is None:
        return
    if git_output(root, "config", "--local", "--unset-all", "core.hooksPath") is None:
        raise config.ConfigError(f"cannot unset core.hooksPath ({held})")
    print(f"unset core.hooksPath, which held {held}", flush=True)


def keep_shims(root: str | Path) -> None:
    """unset_hooks_path after a command of the repo's run in root, which can set one,
    as husky's prepare script does.
    A checkout holding no epicycle.json keeps its hooks."""
    if (Path(root) / config.CONFIG).is_file():
        unset_hooks_path(root)


def write_shims(root: str | Path) -> None:
    """Unsets a core.hooksPath as unset_hooks_path does, and replaces Git LFS's own hook files.
    A hook file of other content stops the call before any change."""
    own = own_hook(root)
    if own:
        raise config.ConfigError(
            f"{own} is a hook of the repo's own; move it aside, then write the shims again"
        )
    folder = hooks_dir(root)
    unset_hooks_path(root)
    folder.mkdir(parents=True, exist_ok=True)
    umask = os.umask(0)
    os.umask(umask)
    for name in NAMES:
        path = folder / name
        if is_shim(path, name):
            continue
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(shim(name))
            os.chmod(tmp, 0o777 & ~umask)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise


def shim_problems(root: str | Path) -> list[str]:
    try:
        folder = hooks_dir(root)
    except config.ConfigError as error:
        return [str(error)]
    fix = "run `epc install`"
    out = []
    for name in NAMES:
        path = folder / name
        if not (path.exists() or path.is_symlink()):
            out.append(f"the shim {path} is missing; {fix}")
        elif not is_shim(path, name):
            out.append(f"the shim {path} differs from this kit version's; {fix}")
    held = turned_aside(root)
    if held is not None:
        if git_output(root, "config", "--local", "--get", "core.hooksPath") is None:
            # The repo's own value overrides a user's or a system's.
            command = shlex.join(["git", "-C", str(root), "config", "core.hooksPath", str(folder)])
            fix = f"run `{command}`"
        out.append(f"core.hooksPath is {held}, which turns the shims aside; {fix}")
    return out
