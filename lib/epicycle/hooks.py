"""The repo's hook shims, and the rules of the push and Git LFS hooks: pre-push's refusals and
the git-lfs pass-through, on where a tracked .gitattributes sets filter=lfs on a non-comment line.

A shim, `<git common dir>/hooks/<name>`, runs `epc hook <name>`: every worktree of the repo
shares it, and each runs the hooks of the kit version its checkout pins.

The shim text is a frozen interface: every kit version writes and checks the same bytes, so a
checkout pinned at any version leaves the shims of a checkout pinned at another as they are.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config

# The hooks the kit runs, each through its shim.
NAMES = ("pre-commit", "commit-msg", "pre-push", "post-checkout", "post-commit", "post-merge")
# The hooks Git LFS installs, which the shims replace and pass through to git-lfs.
LFS_HOOKS = ("pre-push", "post-checkout", "post-commit", "post-merge")
INSTALL = "pipx install epicycle"
SHIM = """#!/bin/sh
# Written by epc: runs the {name} hook of the kit version the checkout pins.
command -v epc >/dev/null 2>&1 || {{ echo "{name}: epc is missing from PATH; install it: {install}" >&2; exit 1; }}
exec epc hook {name} "$@"
"""

ZERO = re.compile(r"0+")


def is_ancestor(old, new):
    return subprocess.run(["git", "merge-base", "--is-ancestor", old, new],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


# A .gitattributes line setting filter=lfs: a pattern, then filter=lfs among its attributes.
LFS_ATTRIBUTE = r"^[[:space:]]*[^#[:space:]].*[[:space:]]filter=lfs([[:space:]]|$)"


def lfs_on(root):
    """Git LFS is on: a tracked .gitattributes sets filter=lfs on a non-comment line."""
    return subprocess.run(["git", "grep", "-q", "-E", LFS_ATTRIBUTE, "--", ":(glob)**/.gitattributes"],
                          cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def symref_target(output):
    """The branch of the first `ref: refs/heads/<branch>` line of `git ls-remote --symref`."""
    for line in output.splitlines():
        match = re.fullmatch(r"ref: refs/heads/(\S+)\s+HEAD", line.strip())
        if match:
            return match.group(1)
    return None


def default_branch(remote, url=None, cwd=None):
    """The remote's default branch, in the checkout holding cwd (default: the current directory):
    refs/remotes/<remote>/HEAD, else the remote's own HEAD; None when neither names one. A cwd
    runs git there, the hooks' git variables aside."""
    env = config.project_env() if cwd is not None else None
    local = subprocess.run(["git", "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD"],
                           cwd=cwd, env=env, capture_output=True, text=True)
    prefix = f"refs/remotes/{remote}/"
    if local.returncode == 0 and local.stdout.strip().startswith(prefix):
        return local.stdout.strip()[len(prefix):]
    asked = subprocess.run(["git", "ls-remote", "--symref", url or remote, "HEAD"],
                           cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return symref_target(asked.stdout) if asked.returncode == 0 else None


def push_refusals(remote, refs, default):
    """A reason per refused line of pre-push's stdin: `<local ref> <sha> <remote ref> <sha>`.

    default: returns the remote's default branch, refused any update, creation and deletion
    included; called only for a push naming a branch. A remote whose default branch cannot be
    read (an empty remote, a failing ls-remote) has none: the first push to an empty remote passes.
    Every ref under refs/heads/task/ is refused: task branches stay local."""
    lines = [line for line in refs.splitlines() if line.split()]
    branches = any(len(line.split()) == 4 and line.split()[2].startswith("refs/heads/") for line in lines)
    protected = default() if branches else None
    out = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            out.append(f"cannot read pre-push input: {line}")
            continue
        local_ref, local_sha, remote_ref, remote_sha = fields
        if protected is not None and remote_ref == f"refs/heads/{protected}":
            out.append(f"refusing an update of {protected} on {remote}: it is the remote's default branch; "
                       f"the user's override is `git push --no-verify`")
        elif remote_ref.startswith("refs/heads/task/"):
            out.append(f"refusing {remote_ref} on {remote}: task branches stay local; land the task with "
                       "epc worktree squash")
        elif ZERO.fullmatch(local_sha):
            out.append(f"refusing to delete {remote_ref} on {remote}")
        elif not ZERO.fullmatch(remote_sha) and not is_ancestor(remote_sha, local_sha):
            out.append(f"refusing a non-fast-forward update of {remote_ref} on {remote}")
    return out


def load(hook):
    """The checkout's root once its config passes; raises ConfigError naming the hook."""
    try:
        root = config.checkout_root()
        config.load(root)
        return root
    except config.ConfigError as error:
        raise config.ConfigError(f"{hook}: {error}")


def pre_push(args, refs):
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
        print(f"{hook}: git-lfs is missing, so the push would leave Git LFS objects behind; install git-lfs",
              file=sys.stderr)
        return 1
    if refs and not refs.endswith("\n"):
        refs += "\n"
    return subprocess.run(["git", "lfs", "pre-push", *args], input=refs, text=True).returncode


def lfs_pass_through(hook, args):
    """Runs `git lfs <hook>` when Git LFS is on and git-lfs is installed. It reads no config
    field, so a checkout of a branch holding an old epicycle.json passes through all the same."""
    try:
        root = config.checkout_root()
    except config.ConfigError as error:
        print(f"{hook}: {error}", file=sys.stderr)
        return 1
    if not lfs_on(root) or not shutil.which("git-lfs"):
        return 0
    return subprocess.run(["git", "lfs", hook, *args]).returncode


# --- shims -------------------------------------------------------------------------------------


def shim(name):
    """The text of name's shim."""
    return SHIM.format(name=name, install=INSTALL)


def is_lfs_hook(name, text):
    """text is Git LFS's own name hook: `command -v git-lfs …` guards, then `git lfs <name> "$@"`."""
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
    return (name in LFS_HOOKS and bool(lines) and lines[-1] == f'git lfs {name} "$@"'
            and all(line.startswith("command -v git-lfs ") for line in lines[:-1]))


def git_output(root, *args):
    """git's stdout in the checkout at root, None where git fails; the hooks' git variables aside."""
    run = subprocess.run(["git", *config.bare_args(root), *args], cwd=root, capture_output=True, text=True,
                         env=config.project_env())
    return run.stdout.strip() if run.returncode == 0 else None


def hooks_dir(root):
    """The repo's common hooks dir, which every worktree of it shares."""
    common = git_output(root, "rev-parse", "--git-common-dir")
    if not common:
        raise config.ConfigError(f"{root} is no git checkout")
    return (Path(root) / common).resolve() / "hooks"


def read_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def is_shim(path, name):
    return read_text(path) == shim(name) and os.access(path, os.X_OK)


def own_hook(root):
    """The first hook file of the repo holding the checkout at root that is neither a shim nor Git
    LFS's own; None where it holds none."""
    folder = hooks_dir(root)
    for name in NAMES:
        path = folder / name
        text = read_text(path) if path.is_file() else None
        if (path.exists() or path.is_symlink()) and text != shim(name) and not is_lfs_hook(name, text or ""):
            return path
    return None


def write_shims(root):
    """Writes the shims into the hooks dir of the repo holding the checkout at root: unsets the
    repo's core.hooksPath, printing the value it held, and replaces Git LFS's own hook files. A
    hook file of any other content stops it before it changes anything, naming the file. A shim
    in place is left as it is."""
    own = own_hook(root)
    if own:
        raise config.ConfigError(f"{own} is a hook of the repo's own; move it aside, then write the shims again")
    folder = hooks_dir(root)
    held = git_output(root, "config", "--local", "--get", "core.hooksPath")
    if held is not None:
        if git_output(root, "config", "--local", "--unset-all", "core.hooksPath") is None:
            raise config.ConfigError(f"cannot unset core.hooksPath ({held})")
        print(f"unset core.hooksPath, which held {held}")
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


def shim_problems(root):
    """Each shim of the repo holding the checkout at root that is missing or differs from this
    kit's text, and the repo's core.hooksPath, which turns the shims aside."""
    try:
        folder = hooks_dir(root)
    except config.ConfigError as error:
        return [str(error)]
    fix = "write the shims: epc install"
    out = []
    for name in NAMES:
        path = folder / name
        if not (path.exists() or path.is_symlink()):
            out.append(f"the shim {path} is missing; {fix}")
        elif not is_shim(path, name):
            out.append(f"the shim {path} differs from this kit version's; {fix}")
    held = git_output(root, "config", "--local", "--get", "core.hooksPath")
    if held is not None:
        out.append(f"core.hooksPath is {held}, which turns the shims aside; {fix}")
    return out
