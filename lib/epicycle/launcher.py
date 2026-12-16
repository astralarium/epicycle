"""The installed `epc` command: picks the kit a command runs and runs that kit's `bin/epc`.

Usage: epc [--kit <version>] <command> [<arguments>]
       epc lock [-h] -- <command> [<arguments>]

`epc lock` is the launcher's own, served in any directory before it picks a kit: it runs the
command in the machine's check turn (lib/epicycle/lock.py), whose files live in `lock/` of the
cache folder. `epc hook pre-commit` in a checkout whose `epicycle.json` holds a check.commit, a
command as `check` included, runs the kit's `bin/epc hook pre-commit` as its child inside a turn,
watching git, its parent, while it waits; a config that fails to read holds no check here, and the
kit that runs reports it. Every other command replaces the launcher with the kit's `bin/epc`.

The kit a command runs (kit_tree), from the current directory:

  - `epc hook` in a checkout of the kit itself (it holds `bin/epc`, its `epicycle.json` no pin):
    that checkout's working tree;
  - in a workspace pinned to `main`: the working tree of the primary checkout holding the kit,
    for every command;
  - `setup`, `init`, `clone` and `convert`: the newest release;
  - `epc hook` in a workspace: the release the checkout holding the current directory pins, else
    the workspace's;
  - every other command in a workspace: the release the workspace pins;
  - outside a workspace: a checkout of the kit runs its own working tree, `epc hook` elsewhere is
    refused, naming `epc convert` or, for a linked worktree of a workspace's primary checkout,
    `epc convert --worktrees <ws>`; anything else runs the newest release, as in a workspace that
    pins nothing.

A workspace pin that names no release that runs is refused, naming `epc --kit <version> install
<version>`.

`epc guard` reads the disk alone: from the session's directory, the workspace's pinned tree in
place, else outside a workspace the newest release the cache holds, else it passes (exit 0). That
kit judges each command against its target, a literal `cd`, `pushd` or `git -C` ahead of it, else
the session's directory: a target outside every workspace passes, but for a linked worktree of a
workspace's repo, and an unresolved target is guarded. A workspace whose `epicycle.json` is not
valid, or whose pin names no tree in place, passes every command with a warning on stderr. The
guard blocks (exit 2) wherever its kit fails to run; `epc guard -h` runs as any other command.

`--kit <version>` runs that release, everywhere. A release a workspace pins runs from its version
folder `<ws>/.epicycle/<version>/`, fetched at its first use and never rewritten; the newest
release and `--kit` run from the cache, `<cache>/<commit>/`. A release is a tag
vMAJOR.MINOR.PATCH on the kit's remote; a <version> of 1.2.3 names v1.2.3. The command runs in
the current directory, so its path arguments resolve against it. Of the workspace's
`epicycle.json` it reads `repos` and the pin alone; the kit that runs checks the rest.

Environment: EPICYCLE_REMOTE (git URL of the kit), EPICYCLE_ARCHIVE (archive URL with
{commit}), EPICYCLE_CACHE (cache directory, its `lock/` the check lock's; default:
$XDG_CACHE_HOME/epicycle, else ~/.cache/epicycle), EPICYCLE_TURN (the marker of the turn a
command runs in).
"""

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import layout

REMOTE = "https://github.com/astralarium/epicycle.git"
ARCHIVE = "https://github.com/astralarium/epicycle/archive/{commit}.tar.gz"
COMMAND = Path("bin") / "epc"
HOOK = "hook"
# The hook the launcher runs inside a turn, where its checkout holds a check.
PRE_COMMIT = "pre-commit"
# The launcher's own command: a command run in the machine's check turn.
LOCK = "lock"
LOCK_USAGE = """usage: epc lock [-h] -- <command> [<arguments>]

Runs <command> with its arguments, no shell, from the current directory with the caller's
environment and streams, in the machine's check turn: one check at a time per user and machine.
While another turn holds the lock it prints `epc: waiting for the check of <holder>` and waits,
without limit. A command inside a turn, a descendant of its holder or one carrying its
EPICYCLE_TURN, runs at once. Its exit status is the command's, 128 + n for a command ended by
signal n; 127 for a command it cannot find, 126 for one it cannot run; a refusal is one line on
stderr and exit status 75, the command unrun. The lock: lock/check and lock/holder of
EPICYCLE_CACHE, else of $XDG_CACHE_HOME/epicycle, else of ~/.cache/epicycle.

  -h  print this usage and run no command"""
LOCK_UNKNOWN = ("epc lock: unknown option {option}, -h its one option; a later epc may add it: "
                "pipx upgrade epicycle")
LOCK_TAKES = "epc lock: takes -- and a command: epc lock [-h] -- <command> [<arguments>]"
# The agent guard: any failure to run it blocks the command, exit 2.
GUARD = "guard"
# The guard's warning on a workspace config error, which passes the command.
GUARD_WARNING = "epc guard: {error}; the guard passes until it is fixed"
# Commands the newest release runs.
NEWEST = ("setup", "init", "clone", "convert")
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT = re.compile(r"[0-9a-f]{40}")


# Set for the bin/epc a command hands its work to: the version a checkout or the workspace pins
# or moves to.
INSTALLER = "EPICYCLE_INSTALLER"
# The refusal of a workspace pin that cannot run.
REPIN = "pin the workspace to a release that runs, at its root: epc --kit <version> install <version>"
CONVERT = "runs inside a workspace; make one of this checkout: epc convert"


class Failure(Exception):
    """A refusal with its reason; the command exits 1."""


class PinFailure(Failure):
    """A pin naming no release that runs: no release version, no such tag, another commit, a tree
    without bin/epc."""


def short(commit):
    return commit[:12]


def release_key(version):
    """(major, minor, patch) of a release version; None for anything else."""
    match = RELEASE.fullmatch(version) if isinstance(version, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


class Releases:
    """The kit remote's release tags and commit archives. remote, archive and cache default to
    the environment's; the cache holds each tag's commit, each downloaded archive and the
    launcher's own version folders."""

    def __init__(self, remote=None, archive=None, cache=None):
        self.remote = remote or os.environ.get("EPICYCLE_REMOTE") or REMOTE
        self.archive = archive or os.environ.get("EPICYCLE_ARCHIVE") or ARCHIVE
        self.cache = Path(cache) if cache else layout.cache_folder()

    def tags(self, *patterns):
        """{version: commit} of the remote's release tags matching patterns, annotated tags peeled."""
        try:
            run = subprocess.run(["git", "ls-remote", "--tags", self.remote, *patterns],
                                 capture_output=True, text=True)
        except OSError as error:
            raise Failure(f"cannot run git: {error.strerror}")
        if run.returncode != 0:
            raise Failure(f"cannot list the tags of {self.remote}: {run.stderr.strip()}")
        refs = dict(reversed(line.split("\t")) for line in run.stdout.splitlines() if "\t" in line)
        tags = {ref[len("refs/tags/"):]: refs.get(f"{ref}^{{}}", sha)
                for ref, sha in refs.items() if not ref.endswith("^{}")}
        return {version: commit for version, commit in tags.items() if RELEASE.fullmatch(version)}

    def tag_entry(self, version):
        return f"{hashlib.sha256(self.remote.encode()).hexdigest()[:16]}-{version}.commit"

    def newest(self):
        """(version, commit) of the newest release."""
        tags = self.tags("refs/tags/v*")
        if not tags:
            raise Failure(f"{self.remote} has no release (vMAJOR.MINOR.PATCH tag)")
        version = max(tags, key=release_key)
        self.store(self.tag_entry(version), tags[version].encode())
        return version, tags[version]

    def resolve(self, version):
        """The commit of a release, from the cache once listed."""
        name = self.tag_entry(version)
        try:
            commit = (self.cache / name).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            commit = ""
        if COMMIT.fullmatch(commit):
            return commit
        tag = f"refs/tags/{version}"
        commit = self.tags(tag, f"{tag}^{{}}").get(version)
        if not commit:
            raise PinFailure(f"{self.remote} has no tag {version}")
        self.store(name, commit.encode())
        return commit

    def newest_cached(self):
        """The cache's version folder of the newest release of the remote it holds whole; None
        where it holds none. Reads the cache alone."""
        prefix = self.tag_entry("")[:-len(".commit")]
        found = []
        try:
            entries = list(self.cache.iterdir())
        except OSError:
            return None
        for entry in entries:
            version = entry.name[len(prefix):-len(".commit")]
            if not (entry.name.startswith(prefix) and entry.name.endswith(".commit") and RELEASE.fullmatch(version)):
                continue
            try:
                commit = entry.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                continue
            if COMMIT.fullmatch(commit) and (self.cache / commit / COMMAND).is_file():
                found.append((release_key(version), self.cache / commit))
        return max(found)[1] if found else None

    def cached(self, commit):
        """The cached archive of commit; None where the cache holds none."""
        try:
            return (self.cache / f"{commit}.tar.gz").read_bytes()
        except OSError:
            return None

    def forget(self, commit):
        with contextlib.suppress(OSError):
            (self.cache / f"{commit}.tar.gz").unlink()

    def download(self, commit):
        import http.client
        import urllib.error
        import urllib.request
        url = self.archive.format(commit=commit)
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                return response.read()
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
            raise Failure(f"cannot download {url}: {error}")

    def store(self, name, data):
        """Writes a cache entry; a cache that cannot take it only costs a later download."""
        tmp = None
        try:
            self.cache.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.cache, prefix=f".{name}.")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, self.cache / name)
        except OSError:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)


def write_tree(data, commit, target):
    """Writes the tree of commit's archive, its top directory dropped, into the empty folder
    target; a file under a symlink of the archive is refused."""
    import io
    import tarfile
    import zlib
    umask = os.umask(0)
    os.umask(umask)
    links = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            stamped = tar.pax_headers.get("comment")
            if stamped and stamped != commit:
                raise Failure(f"archive for {short(commit)} holds commit {short(stamped)}")
            for member in tar:
                parts = member.name.rstrip("/").split("/")[1:]
                if not parts:
                    continue
                if member.name.startswith("/") or any(p in ("", ".", "..") for p in parts) \
                        or any("/".join(parts[:i]) in links for i in range(1, len(parts))):
                    raise Failure(f"archive of {short(commit)} holds an unsafe path: {member.name}")
                path = target.joinpath(*parts)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                elif member.issym():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(member.linkname, path)
                    links.add("/".join(parts))
                elif member.isreg():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(tar.extractfile(member).read())
                    path.chmod((0o777 if member.mode & 0o100 else 0o666) & ~umask)
    except (tarfile.TarError, EOFError, zlib.error) as error:
        raise Failure(f"archive of {short(commit)} is unreadable: {error}")
    if not (target / COMMAND).is_file():
        raise PinFailure(f"the kit at {short(commit)} holds no {COMMAND}")


def fill(target, commit, releases):
    """Writes commit's tree into the empty folder target: from the cached archive, else a
    download, cached once it writes; a cached archive that fails to write is downloaded again."""
    data = releases.cached(commit)
    if data is not None:
        try:
            return write_tree(data, commit, target)
        except (Failure, OSError):
            releases.forget(commit)
            shutil.rmtree(target)
            target.mkdir()
    data = releases.download(commit)
    write_tree(data, commit, target)
    releases.store(f"{commit}.tar.gz", data)


def version_folder(folder, version, commit=None, releases=None):
    """folder, holding the tree of release version: a folder in place is kept as it is; a missing
    one is fetched, refusing a release whose commit differs from commit where given, written
    under a temporary name and renamed into place."""
    folder = Path(folder)
    if folder.is_dir():
        return folder
    releases = releases or Releases()
    resolved = releases.resolve(version)
    if commit and resolved != commit:
        raise PinFailure(f"{version} points at {short(resolved)}, but the pin's commit is {short(commit)}")
    folder.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f".{folder.name}."))
    try:
        umask = os.umask(0)
        os.umask(umask)
        tmp.chmod(0o777 & ~umask)
        fill(tmp, resolved, releases)
        try:
            os.rename(tmp, folder)
        except OSError:
            if not folder.is_dir():  # a concurrent run placed it first
                raise
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    return folder


def workspace_release(workspace, version, commit=None, releases=None):
    """The workspace's version folder of release version, fetched where missing."""
    if not isinstance(version, str) or not RELEASE.fullmatch(version):
        raise PinFailure(f"{version!r} is no release version (vMAJOR.MINOR.PATCH)")
    return version_folder(Path(workspace.root) / layout.VERSIONS / version, version, commit, releases)


def cached_release(version=None, releases=None):
    """The cache's version folder of release version, the newest for None."""
    releases = releases or Releases()
    if version:
        commit = releases.resolve(version)
    else:
        version, commit = releases.newest()
    return version_folder(releases.cache / commit, version, commit, releases)


def read_pin(root):
    """(version, commit) of the epicycle.json at root; (None, None) where it pins nothing or
    fails to read, which the kit that runs reports."""
    try:
        data = layout.read_config(root) or {}
    except layout.LayoutError:
        data = {}
    pin = [data.get(key) for key in ("version", "commit")]
    return tuple(value if isinstance(value, str) and value else None for value in pin)


def is_own_kit(root):
    """root is a checkout of the kit: it holds bin/epc, and its epicycle.json no pin."""
    return (root is not None and (root / COMMAND).is_file() and (root / layout.CONFIG).is_file()
            and read_pin(root)[0] is None)


def same_kit(tree, kit):
    """The kit trees tree and kit hold the same bin/epc and lib/epicycle/."""
    def sources(root):
        root = Path(root)
        return {path.relative_to(root).as_posix(): path.read_bytes()
                for path in [root / COMMAND, *sorted((root / "lib" / "epicycle").glob("*.py"))] if path.is_file()}
    return sources(tree) == sources(kit)


def kit_primary(workspace):
    """The primary checkout holding the kit, which a workspace pinned to main runs."""
    for repo in workspace.repos:
        primary = layout.path(workspace, repo)
        if (primary / COMMAND).is_file():
            return primary
    raise Failure(f"{workspace.root / layout.CONFIG} pins {layout.MAIN}, and no primary checkout holds {COMMAND}")


def version_tree(root, version):
    """The workspace's version folder of version at root, where it holds bin/epc; else None."""
    folder = Path(root) / layout.VERSIONS / version
    return folder if RELEASE.fullmatch(version or "") and (folder / COMMAND).is_file() else None


def pinned_tree(workspace):
    """The kit tree the workspace pins, read from disk alone: the primary checkout holding the kit
    for main, else the version folder in place."""
    if workspace.version == layout.MAIN:
        return kit_primary(workspace)
    if not workspace.version:
        raise Failure(f"{workspace.root / layout.CONFIG} pins no version; epc install at the workspace root pins it")
    tree = version_tree(workspace.root, workspace.version)
    if tree is None:
        raise Failure(f"the workspace's version folder {Path(workspace.root) / layout.VERSIONS / workspace.version} "
                      "is missing; epc install at the workspace root fetches it")
    return tree


def guard_tree(directory, releases=None):
    """The kit tree whose bin/epc runs the guard called in directory, read from disk alone: the
    workspace's pinned tree in place, else the newest release the cache holds; None outside a
    workspace with an empty cache and for a workspace whose config or pin fails, warned on stderr,
    where the guard passes."""
    try:
        root = layout.find_workspace(Path(directory).resolve())
        if root is None:
            return (releases or Releases()).newest_cached()
        return pinned_tree(layout.read_workspace(root))
    except (Failure, layout.LayoutError) as error:
        print(GUARD_WARNING.format(error=error), file=sys.stderr)
        return None


def checked_out_branch(checkout):
    """The branch checked out at checkout, as git reads it, reftable included; None where its HEAD
    is detached or git fails."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")}
    try:
        run = subprocess.run(["git", "symbolic-ref", "-q", "--short", "HEAD"], cwd=checkout, capture_output=True,
                             text=True, env=env)
    except OSError:
        return None
    return (run.stdout.strip() or None) if run.returncode == 0 else None


def outside_refusal(checkout):
    """The refusal of epc hook in the checkout at checkout, which no workspace holds: the convert
    moving it into its workspace for a linked worktree whose primary sits in one, else epc convert."""
    held = layout.stray_workspace(checkout) if checkout else None
    return f"runs inside a workspace; move this worktree into its workspace: epc convert --worktrees {held}" \
        if held else CONVERT


def kit_tree(directory, command, releases=None):
    """The kit tree whose bin/epc runs command called in directory: a working tree, or a version
    folder, fetched where missing (module header)."""
    directory = Path(directory).resolve()
    checkout = layout.checkout_root(directory)
    own = checkout if is_own_kit(checkout) else None
    if command == HOOK and own:
        return own
    root = layout.find_workspace(directory)
    if root is None:
        if command == HOOK:
            raise Failure(outside_refusal(checkout))
        return own or cached_release(releases=releases)
    workspace = layout.read_workspace(root)
    if workspace.commit is not None and not workspace.version:
        raise Failure(f"{root / layout.CONFIG} pins a commit and no version; {REPIN}")
    if workspace.version == layout.MAIN:
        return kit_primary(workspace)
    if command in NEWEST:
        return cached_release(releases=releases)
    if command == HOOK:
        checkout = layout.place(workspace, directory).root
        pinned = read_pin(checkout) if checkout else (None, None)
        if pinned[0]:
            return workspace_release(workspace, *pinned, releases)
    if not workspace.version:
        return cached_release(releases=releases)
    try:
        return workspace_release(workspace, workspace.version, workspace.commit, releases)
    except PinFailure as error:
        raise PinFailure(f"{error}; {REPIN}")


def check_commit(root):
    """check.commit of the epicycle.json at root, a command as check included; None where root is
    None, or its config holds none or fails to read, which the kit that runs reports."""
    try:
        data = layout.read_config(root) if root is not None else None
    except (layout.LayoutError, OSError):
        data = None
    check = data.get("check") if data else None
    command = check.get("commit") if isinstance(check, dict) else check
    return command if isinstance(command, str) and command.strip() else None


def serve_lock(arguments):
    """Runs `epc lock` with arguments, its options before `--` and the command after; its exit
    status, the lock's refusal status for a call it refuses."""
    from . import lock
    split = arguments.index("--") if "--" in arguments else len(arguments)
    options, command = arguments[:split], arguments[split + 1:]
    first = options[0] if options else None
    if first == "-h":
        print(LOCK_USAGE)
        return 0
    if first is None and command and command[0]:
        return lock.take(command)
    unknown_option = first is not None and first.startswith("-") and first != "-"
    print(LOCK_UNKNOWN.format(option=first) if unknown_option else LOCK_TAKES, file=sys.stderr)
    return lock.REFUSED


def split_kit(argv):
    """(the --kit version or None, the remaining arguments); --kit leads the arguments."""
    if argv[:1] == ["--kit"]:
        if len(argv) < 2:
            raise Failure("--kit takes a version")
        version, rest = argv[1], argv[2:]
    elif argv[:1] and argv[0].startswith("--kit="):
        version, rest = argv[0][len("--kit="):], argv[1:]
    else:
        return None, argv
    version = version if version.startswith("v") else f"v{version}"
    if not RELEASE.fullmatch(version):
        raise Failure(f"--kit {version} is not a release version (MAJOR.MINOR.PATCH)")
    return version, rest


def run_guard(command, arguments):
    """Runs the guard, mapping any exit but 0 and 2 to 2, which blocks."""
    status = subprocess.run([str(command), *arguments]).returncode
    if status in (0, 2):
        return status
    print(f"epc: the guard exited {status} and fails closed", file=sys.stderr)
    return 2


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    guarding = False
    try:
        version, arguments = split_kit(argv)
        if arguments[:1] == [LOCK]:
            return serve_lock(arguments[1:])
        guarding = arguments[:1] == [GUARD] and arguments[1:] not in (["-h"], ["--help"])
        if guarding and not version:
            tree = guard_tree(Path.cwd())
            return 0 if tree is None else run_guard(tree / COMMAND, arguments)
        if version:
            tree = cached_release(version)
        else:
            tree = kit_tree(Path.cwd(), arguments[0] if arguments else None)
        command = tree / COMMAND
        if guarding:
            return run_guard(command, arguments)
        if arguments[:2] == [HOOK, PRE_COMMIT] and check_commit(layout.checkout_root(Path.cwd())):
            from . import lock
            return lock.take([str(command), *arguments], watch=True)
        try:
            os.execv(str(command), [str(command), *arguments])
        except OSError as error:
            raise Failure(f"cannot run {command}: {error.strerror}")
    except (Failure, layout.LayoutError) as error:
        print(f"epc: {error}{' (the guard fails closed)' if guarding else ''}", file=sys.stderr)
        return 2 if guarding else 1
    except OSError as error:  # a version folder failing to write
        where = f": {error.filename}" if error.filename else ""
        print(f"epc: {error.strerror or error}{where}{' (the guard fails closed)' if guarding else ''}",
              file=sys.stderr)
        return 2 if guarding else 1
    except KeyboardInterrupt:
        return 130
