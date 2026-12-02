"""The rules of the push and Git LFS hooks: pre-push's refusals and the git-lfs pass-through."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import config

ZERO = re.compile(r"0+")


def is_ancestor(old, new):
    return subprocess.run(["git", "merge-base", "--is-ancestor", old, new],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def push_refusals(remote, refs, protected):
    """A reason per refused line of pre-push's stdin: `<local ref> <sha> <remote ref> <sha>`.

    protected: branch names refused any update, creation and deletion included."""
    out = []
    for line in refs.splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) != 4:
            out.append(f"cannot read pre-push input: {line}")
            continue
        local_ref, local_sha, remote_ref, remote_sha = fields
        branch = remote_ref[len("refs/heads/"):] if remote_ref.startswith("refs/heads/") else None
        if branch in protected:
            out.append(f"refusing an update of {branch} on {remote}: {config.CONFIG} lists it as protected; "
                       f"the user's override is `git push --no-verify`")
        elif ZERO.fullmatch(local_sha):
            out.append(f"refusing to delete {remote_ref} on {remote}")
        elif not ZERO.fullmatch(remote_sha) and not is_ancestor(remote_sha, local_sha):
            out.append(f"refusing a non-fast-forward update of {remote_ref} on {remote}")
    return out


def load(hook):
    """The checkout's config; raises ConfigError naming the hook."""
    try:
        return config.load(config.checkout_root())
    except config.ConfigError as error:
        raise config.ConfigError(f"{hook}: {error}")


def pre_push(args, refs):
    hook = "pre-push"
    try:
        kit = load(hook)
    except config.ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    refusals = push_refusals(args[0] if args else "the remote", refs, kit.protected)
    for reason in refusals:
        print(f"{hook}: {reason}", file=sys.stderr)
    if refusals:
        return 1
    if not kit.lfs:
        return 0
    if not shutil.which("git-lfs"):
        print(f"{hook}: git-lfs is missing, so the push would leave Git LFS objects behind; install git-lfs",
              file=sys.stderr)
        return 1
    if refs and not refs.endswith("\n"):
        refs += "\n"
    return subprocess.run(["git", "lfs", "pre-push", *args], input=refs, text=True).returncode


def lfs_pass_through(hook, args):
    """Runs `git lfs <hook>` when Git LFS is on and git-lfs is installed."""
    try:
        if not load(hook).lfs or not shutil.which("git-lfs"):
            return 0
    except config.ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    return subprocess.run(["git", "lfs", hook, *args]).returncode


def post_checkout(here, args):
    """`git worktree add` runs the calling checkout's post-checkout inside the new worktree: the
    copy `here` hands off to that worktree's own copy, and does nothing where it has none."""
    try:
        own = config.checkout_root() / ".agent-kit" / "hooks" / "post-checkout"
    except config.ConfigError:
        return 0
    if own.resolve() != Path(here).resolve():
        if own.is_file() and os.access(own, os.X_OK):
            os.execv(str(own), [str(own), *args])
        return 0
    return lfs_pass_through("post-checkout", args)
