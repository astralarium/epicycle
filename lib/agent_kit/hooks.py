"""The rules of the push and Git LFS hooks.

pre-push refuses updates of the protected branch on the remote, remote ref deletions and
non-fast-forward updates (KIT_ALLOW_MAIN=1 lifts them), then hands the pushed refs to
`git lfs pre-push` when `agent-kit.json` turns Git LFS on. The post-* hooks pass through to
git-lfs when it is on and installed.
"""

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


def push_refusals(remote, refs):
    """A reason per refused line of pre-push's stdin: `<local ref> <sha> <remote ref> <sha>`."""
    out = []
    suffix = f"({config.OVERRIDE}=1 overrides)"
    for line in refs.splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) != 4:
            out.append(f"cannot read pre-push input: {line}")
            continue
        local_ref, local_sha, remote_ref, remote_sha = fields
        if remote_ref == f"refs/heads/{config.PROTECTED_BRANCH}":
            out.append(f"refusing to update {config.PROTECTED_BRANCH} on {remote}; open a pull request {suffix}")
        elif ZERO.fullmatch(local_sha):
            out.append(f"refusing to delete {remote_ref} on {remote} {suffix}")
        elif not ZERO.fullmatch(remote_sha) and not is_ancestor(remote_sha, local_sha):
            out.append(f"refusing a non-fast-forward update of {remote_ref} on {remote} {suffix}")
    return out


def lfs_on(hook):
    """Whether agent-kit.json turns Git LFS on; raises ConfigError naming the hook."""
    try:
        return config.load(config.checkout_root()).lfs
    except config.ConfigError as error:
        raise config.ConfigError(f"{hook}: {error}")


def pre_push(args, refs):
    hook = "pre-push"
    if not config.overridden():
        refusals = push_refusals(args[0] if args else "the remote", refs)
        for reason in refusals:
            print(f"{hook}: {reason}", file=sys.stderr)
        if refusals:
            return 1
    try:
        if not lfs_on(hook):
            return 0
    except config.ConfigError as error:
        print(error, file=sys.stderr)
        return 1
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
        if not lfs_on(hook) or not shutil.which("git-lfs"):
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
