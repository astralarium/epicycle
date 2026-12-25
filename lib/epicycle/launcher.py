"""The installed `epc` command: runs the `bin/epc` of the kit a command takes.

Usage: epc [--kit <version>] <command> [<arguments>]
       epc lock [-h] -- <command> [<arguments>]
       epc --version

Environment: `epc -h` lists each variable.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import environment
from . import layout

REMOTE = environment.REMOTE.default
ARCHIVE = environment.ARCHIVE.default
COMMAND = Path("bin") / "epc"
# The top-level entries of a release's archive that a consumer runs or reads.
ENTRIES = ("bin", "lib", "hooks", "skills", "agents", "blocks", "DEVELOPMENT.md", "LICENSE")
HOOK = "hook"
LOCK = "lock"
LOCK_SYNOPSIS = "epc lock [-h] -- <command> [<arguments>]"
LOCK_DESCRIPTION = """Run <command> with its arguments, with no shell, in the current directory,
with the caller's environment and streams, in the machine's check turn:
one turn at a time per user and machine, across workspaces.
While another turn holds the lock, epc prints `epc: waiting for the check of <holder>`
and waits without limit.
A command inside a turn runs at once: a descendant of the holder, or one carrying its EPICYCLE_TURN.
It exits with the command's status:
128 + n for a command ended by signal n, 127 for a command not found, 126 for one not runnable.
A refusal is one line on stderr and exit status 75, the command unrun.
The lock is lock/check and lock/holder in EPICYCLE_CACHE,
else in $XDG_CACHE_HOME/epicycle, else in ~/.cache/epicycle.
Where the checkout names a check.feature,
epc task finish and epc worktree merge hold a turn from their build to their push;
epc worktree check and epc check run their check in one.
The installed epc serves this command."""
LOCK_USAGE = f"""usage: {LOCK_SYNOPSIS}

{LOCK_DESCRIPTION}

  -h  print this usage and run no command"""
LOCK_UNKNOWN = (
    "epc lock: unknown option {option}, -h its one option; a later epc may add the option: "
    "run `pipx upgrade epicycle`"
)
LOCK_TAKES = f"epc lock: takes -- and a command: {LOCK_SYNOPSIS}"
GUARD = "guard"
# The command that gives the user's answer, which runs where no kit may.
MANAGE = "repo manage"
GUARD_WARNING = "epc guard: {error}; the guard passes until the error is fixed"
NEWEST = ("init", "clone", "convert")
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT = re.compile(r"[0-9a-f]{40}")


INSTALLER = environment.INSTALLER.name
REPIN = (
    "run `epc --kit <version> install <version>` at the workspace root, naming a release that runs"
)
OUTSIDE = "runs inside a workspace; run `epc setup`"
REPAIR = "git records this worktree at another folder; run `git worktree repair` here"


class Failure(Exception):
    """A refusal; the command exits 1."""


class PinFailure(Failure):
    """A pin naming no release that runs."""


def short(commit: str) -> str:
    return commit[:12]


def release_key(version: object) -> tuple[int, ...] | None:
    match = RELEASE.fullmatch(version) if isinstance(version, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def release_order(version: object) -> tuple[int, ...]:
    """The release_key of a version already known to be a release."""
    key = release_key(version)
    assert key is not None
    return key


class Releases:
    """Release tags and commit archives of the kit remote.
    remote, archive and cache default to their environment variables."""

    def __init__(
        self, remote: str | None = None, archive: str | None = None, cache: str | Path | None = None
    ) -> None:
        self.remote = remote or environment.REMOTE.read()
        self.archive = archive or environment.ARCHIVE.read()
        self.cache = Path(cache) if cache else layout.cache_folder()

    @property
    def shown(self) -> str:
        """The remote as messages print it."""
        return layout.bare_url(self.remote)

    def tags(self, *patterns: str) -> dict[str, str]:
        try:
            run = subprocess.run(
                ["git", "ls-remote", "--tags", self.remote, *patterns],
                capture_output=True,
                text=True,
            )
        except OSError as error:
            raise Failure(f"cannot run git: {error.strerror}")
        if run.returncode != 0:
            said = layout.bare_text(run.stderr.strip())
            raise Failure(f"cannot list the tags of {self.shown}: {said}")
        refs = {
            ref: sha
            for sha, ref in (line.split("\t") for line in run.stdout.splitlines() if "\t" in line)
        }
        tags = {
            ref[len("refs/tags/") :]: refs.get(f"{ref}^{{}}", sha)
            for ref, sha in refs.items()
            if not ref.endswith("^{}")
        }
        return {version: commit for version, commit in tags.items() if RELEASE.fullmatch(version)}

    def tag_entry(self, version: str) -> str:
        return f"{hashlib.sha256(self.remote.encode()).hexdigest()[:16]}-{version}.commit"

    def newest(self) -> tuple[str, str]:
        """(version, commit) of the newest release."""
        tags = self.tags("refs/tags/v*")
        if not tags:
            raise Failure(f"{self.shown} has no release (vMAJOR.MINOR.PATCH tag)")
        version = max(tags, key=lambda tag: release_key(tag) or ())
        self.store(self.tag_entry(version), tags[version].encode())
        return version, tags[version]

    def resolve(self, version: str) -> str:
        """The commit of a release, cached once listed."""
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
            raise PinFailure(f"{self.shown} has no tag {version}")
        self.store(name, commit.encode())
        return commit

    def newest_cached(self) -> Path | None:
        """The folder of the newest cached release, read only from disk;
        None where the cache holds none."""
        prefix = self.tag_entry("")[: -len(".commit")]
        found = []
        try:
            entries = list(self.cache.iterdir())
        except OSError:
            return None
        for entry in entries:
            version = entry.name[len(prefix) : -len(".commit")]
            if not (
                entry.name.startswith(prefix)
                and entry.name.endswith(".commit")
                and RELEASE.fullmatch(version)
            ):
                continue
            try:
                commit = entry.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                continue
            if COMMIT.fullmatch(commit) and (self.cache / commit / COMMAND).is_file():
                found.append((release_key(version), self.cache / commit))
        return max(found)[1] if found else None

    def cached(self, commit: str) -> bytes | None:
        try:
            return (self.cache / f"{commit}.tar.gz").read_bytes()
        except OSError:
            return None

    def forget(self, commit: str) -> None:
        with contextlib.suppress(OSError):
            (self.cache / f"{commit}.tar.gz").unlink()

    def download(self, commit: str) -> bytes:
        import http.client
        import urllib.error
        import urllib.request

        url = self.archive.format(commit=commit)
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                return response.read()
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
            raise Failure(f"cannot download {url}: {error}")

    def store(self, name: str, data: bytes) -> None:
        """A failed cache write costs a later download."""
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


def write_tree(data: bytes, commit: str, target: Path) -> None:
    """Writes the archive's bin/, lib/, hooks/, skills/, agents/, blocks/, DEVELOPMENT.md
    and LICENSE, without its top directory.
    Refuses an unsafe path or a file under an archive symlink, in any member."""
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
                if (
                    member.name.startswith("/")
                    or any(p in ("", ".", "..") for p in parts)
                    or any("/".join(parts[:i]) in links for i in range(1, len(parts)))
                ):
                    raise Failure(f"archive of {short(commit)} holds an unsafe path: {member.name}")
                if member.issym():
                    links.add("/".join(parts))
                if parts[0] not in ENTRIES:
                    continue
                path = target.joinpath(*parts)
                if member.isdir():
                    path.mkdir(parents=True, exist_ok=True)
                elif member.issym():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(member.linkname, path)
                elif member.isreg():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    content = tar.extractfile(member)
                    assert content is not None
                    path.write_bytes(content.read())
                    path.chmod((0o777 if member.mode & 0o100 else 0o666) & ~umask)
    except (tarfile.TarError, EOFError, zlib.error) as error:
        raise Failure(f"archive of {short(commit)} is unreadable: {error}")
    if not (target / COMMAND).is_file():
        raise PinFailure(f"the kit at {short(commit)} holds no {COMMAND}")


def fill(target: Path, commit: str, releases: Releases) -> None:
    """A cached archive that fails to write is downloaded again."""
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


def compile_library(tree: Path) -> None:
    """Writes checked-hash bytecode of tree's lib/ for PATH's python3, which runs tree's scripts.
    Silent: a missing python3 or a failing compile costs a compile at each run."""
    python = shutil.which("python3")
    if not python:
        return
    command = [python, "-I", "-m", "compileall", "-q", "--invalidation-mode", "checked-hash"]
    with contextlib.suppress(OSError):
        subprocess.run([*command, str(tree / "lib")], capture_output=True)


def version_folder(
    folder: str | Path, version: str, commit: str | None = None, releases: Releases | None = None
) -> Path:
    """Returns folder where it holds bin/epc.
    Else fetches the release under a temporary name, compiles its lib/ and renames it into place;
    refuses a release whose commit differs from commit."""
    folder = Path(folder)
    if (folder / COMMAND).is_file():
        return folder
    releases = releases or Releases()
    resolved = releases.resolve(version)
    if commit and resolved != commit:
        raise PinFailure(
            f"{version} points at {short(resolved)}, but the pin's commit is {short(commit)}"
        )
    folder.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f".{folder.name}."))
    aside = None
    try:
        umask = os.umask(0)
        os.umask(umask)
        tmp.chmod(0o777 & ~umask)
        fill(tmp, resolved, releases)
        compile_library(tmp)
        if not (folder / COMMAND).is_file():
            aside = Path(tempfile.mkdtemp(dir=folder.parent, prefix=f".{folder.name}."))
            with contextlib.suppress(FileNotFoundError):
                os.rename(folder, aside / folder.name)
        try:
            os.rename(tmp, folder)
        except OSError:
            if not (folder / COMMAND).is_file():  # a concurrent run placed it first
                raise
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        if aside:
            shutil.rmtree(aside, ignore_errors=True)
    return folder


def workspace_release(
    workspace: layout.Workspace,
    version: str | None,
    commit: str | None = None,
    releases: Releases | None = None,
) -> Path:
    if not isinstance(version, str) or not RELEASE.fullmatch(version):
        raise PinFailure(f"{version!r} is no release version (vMAJOR.MINOR.PATCH)")
    return version_folder(
        Path(workspace.root) / layout.VERSIONS / version, version, commit, releases
    )


def cached_release(version: str | None = None, releases: Releases | None = None) -> Path:
    releases = releases or Releases()
    if version:
        commit = releases.resolve(version)
    else:
        version, commit = releases.newest()
    return version_folder(releases.cache / commit, version, commit, releases)


def read_pin(root: str | Path) -> tuple[str | None, str | None]:
    """(version, commit); None for a field the config leaves unpinned.
    (None, None) where the config fails to read; the running kit reports that."""
    try:
        data = layout.read_config(root) or {}
    except layout.LayoutError:
        data = {}
    version, commit = data.get("version"), data.get("commit")
    return (
        version if isinstance(version, str) and version else None,
        commit if isinstance(commit, str) and commit else None,
    )


def is_own_kit(root: Path | None) -> bool:
    return (
        root is not None
        and (root / COMMAND).is_file()
        and (root / layout.CONFIG).is_file()
        and read_pin(root)[0] is None
    )


def same_kit(tree: str | Path, kit: str | Path) -> bool:
    def sources(root: str | Path) -> dict[str, bytes]:
        root = Path(root)
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in [root / COMMAND, *sorted((root / "lib" / "epicycle").glob("*.py"))]
            if path.is_file()
        }

    return sources(tree) == sources(kit)


def address(url: str) -> str:
    """The host and path of url, equal for the https, ssh and scp-like forms of one repo."""
    rest = re.sub(r"^(?:[a-z+]+://)?(?:[^/@]+@)?", "", url.lower()).replace(":", "/", 1)
    return rest.rstrip("/").removesuffix(".git")


def from_kit(entry: object) -> bool:
    """Whether the origin that a repo's workspace entry names is the kit's."""
    remotes = entry.get("remotes") if isinstance(entry, dict) else None
    origin = remotes.get("origin") if isinstance(remotes, dict) else None
    return isinstance(origin, str) and address(origin) == address(environment.REMOTE.read())


def kit_primary(workspace: layout.Workspace) -> Path:
    """The first primary checkout of the kit among the managed repos,
    then among the repos of the kit's origin that await the user's answer;
    one whose epicycle.json wrongly pins a version counts only where no other is there."""
    entries = workspace.repos.items()
    kits = [repo for repo, entry in entries if from_kit(entry)]
    awaiting = [repo for repo in kits if layout.MANAGED not in workspace.repos[repo]]
    repos = [repo for repo in workspace.repos if layout.managed(workspace, repo)] + awaiting
    held = [layout.path(workspace, repo) for repo in repos]
    held = [
        root for root in held if all((root / name).is_file() for name in (COMMAND, layout.CONFIG))
    ]
    if not held:
        raise Failure(
            f"{workspace.root / layout.CONFIG} pins {layout.MAIN}, and no managed repo's primary "
            f"checkout holds {COMMAND} and {layout.CONFIG}; the user runs "
            f"`epc {MANAGE} {kits[0] if kits else '<repo>'}`, naming the kit's folder"
        )
    return next(filter(is_own_kit, held), held[0])


def version_tree(root: str | Path, version: str) -> Path | None:
    folder = Path(root) / layout.VERSIONS / version
    return folder if RELEASE.fullmatch(version or "") and (folder / COMMAND).is_file() else None


def pinned_tree(workspace: layout.Workspace) -> Path:
    """Reads only from disk."""
    if workspace.version == layout.MAIN:
        return kit_primary(workspace)
    if not workspace.version:
        raise Failure(
            f"{workspace.root / layout.CONFIG} pins no version; run `epc install` at the workspace root"
        )
    tree = version_tree(workspace.root, workspace.version)
    if tree is None:
        raise Failure(
            f"the workspace's version folder {Path(workspace.root) / layout.VERSIONS / workspace.version} "
            "is missing; run `epc install` at the workspace root"
        )
    return tree


def guard_tree(directory: str | Path, releases: Releases | None = None) -> Path | None:
    """The workspace's pinned tree; outside a workspace, the newest cached release.
    Reads only from disk.
    None where the guard passes: an empty cache, or a workspace whose config or pin fails,
    with a warning on stderr."""
    try:
        root = layout.find_workspace(Path(directory).resolve())
        if root is None:
            return (releases or Releases()).newest_cached()
        return pinned_tree(layout.read_workspace(root))
    except (Failure, layout.LayoutError) as error:
        print(GUARD_WARNING.format(error=error), file=sys.stderr)
        return None


def checked_out_branch(checkout: str | Path) -> str | None:
    """None where HEAD is detached or git fails."""
    env = environment.copy(without=("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"))
    try:
        run = subprocess.run(
            ["git", "symbolic-ref", "-q", "--short", "HEAD"],
            cwd=checkout,
            capture_output=True,
            text=True,
            env=env,
        )
    except OSError:
        return None
    return (run.stdout.strip() or None) if run.returncode == 0 else None


def hook_place(directory: str | Path) -> layout.Place | None:
    """The workspace and checkout a git hook in directory serves; None where no workspace does.
    A linked worktree outside every workspace takes the one holding its repo's primary checkout,
    where git records the worktree at this folder; a copied or forged .git file takes none.
    Refuses in a moved worktree.
    As for git, a folder put at the recorded path with the worktree's .git file is the worktree."""
    root = layout.find_workspace(directory)
    if root is not None:
        return layout.place(layout.read_workspace(root), directory)
    checkout = layout.checkout_root(directory)
    root = layout.stray_workspace(checkout) if checkout else None
    if checkout is None or root is None:
        return None
    gitdir = layout.gitdir_of(checkout)
    assert gitdir is not None
    admin = gitdir.resolve()
    recorded = layout.recorded_path(admin)
    if admin.parent != layout.common_dir(admin) / "worktrees" or recorded is None:
        return None
    try:
        if not os.path.samefile(recorded, checkout):
            return None
    except FileNotFoundError:
        raise Failure(REPAIR) from None
    except OSError:
        return None
    workspace = layout.read_workspace(root)
    return layout.Place(workspace, checkout, layout.repo_of(workspace, admin))


def running_tree(releases: Releases | None = None) -> Path:
    """The tree this launcher runs from; for one installed as a package, the newest release's."""
    own = Path(__file__).resolve().parents[2]
    return own if (own / COMMAND).is_file() else cached_release(releases=releases)


def epc_argv() -> list[str]:
    """The command prefix running epc: PATH's, else this tree's."""
    found = shutil.which("epc")
    return (
        [found] if found else [sys.executable, str(Path(__file__).resolve().parents[2] / COMMAND)]
    )


def kit_tree(directory: str | Path, command: str | None, releases: Releases | None = None) -> Path:
    """The kit tree whose `bin/epc` runs command in directory; fetches a missing version folder.
    Outside a workspace, a command that pins nothing runs the newest cached release
    where the fetch fails.
    Only a managed repo's checkout picks it, by its pin,
    or in a workspace that pins main, for a hook of the kit's repo, as its own tree."""
    directory = Path(directory).resolve()
    found = hook_place(directory) if command == HOOK else None
    if command == HOOK and found is None:
        raise Failure(OUTSIDE)
    root = found.workspace.root if found else layout.find_workspace(directory)
    if root is None:
        releases = releases or Releases()
        try:
            return cached_release(releases=releases)
        except Failure as error:
            newest = None if command in NEWEST else releases.newest_cached()
            if newest is None:
                raise
            line = " ".join(str(error).split())
            print(f"epc: {line}; running the newest cached release", file=sys.stderr)
            return newest
    workspace = layout.read_workspace(root)
    picking = found.root if found and layout.managed(workspace, found.repo) else None
    if workspace.commit is not None and not workspace.version:
        raise Failure(f"{root / layout.CONFIG} pins a commit and no version; {REPIN}")
    if workspace.version == layout.MAIN:
        try:
            primary = kit_primary(workspace)
        except Failure:
            if command != MANAGE:
                raise
            return running_tree(releases)
        own = picking if found and found.repo == primary.name else None
        return own if own and is_own_kit(own) else primary
    if command in NEWEST:
        return cached_release(releases=releases)
    if picking:
        pinned = read_pin(picking)
        if pinned[0]:
            return workspace_release(workspace, *pinned, releases)
    if not workspace.version:
        return cached_release(releases=releases)
    try:
        return workspace_release(workspace, workspace.version, workspace.commit, releases)
    except PinFailure as error:
        raise PinFailure(f"{error}; {REPIN}")


def serve_lock(arguments: list[str]) -> int:
    """Returns the refusal status for a call the lock refuses."""
    from . import lock

    split = arguments.index("--") if "--" in arguments else len(arguments)
    options, command = arguments[:split], arguments[split + 1 :]
    first = options[0] if options else None
    if first in ("-h", "--help"):
        print(LOCK_USAGE)
        return 0
    if first is None and command and command[0]:
        return lock.take(command)
    unknown_option = first is not None and first.startswith("-") and first != "-"
    print(LOCK_UNKNOWN.format(option=first) if unknown_option else LOCK_TAKES, file=sys.stderr)
    return lock.REFUSED


def print_version() -> int:
    """Reads only from disk."""
    import importlib.metadata

    try:
        print(f"epc {importlib.metadata.version('epicycle')}")
    except importlib.metadata.PackageNotFoundError:
        print(f"epc, from {Path(__file__).resolve().parent}")
    root = layout.find_workspace(Path.cwd())
    if root is not None:
        print(f"{root} pins {layout.read_workspace(root).version or 'nothing'}")
    return 0


def split_kit(argv: list[str]) -> tuple[str | None, list[str]]:
    """Takes a leading --kit from argv."""
    if argv[:1] == ["--kit"]:
        if len(argv) < 2:
            raise Failure("--kit takes a version")
        version, rest = argv[1], argv[2:]
    elif argv[:1] and argv[0].startswith("--kit="):
        version, rest = argv[0][len("--kit=") :], argv[1:]
    else:
        return None, argv
    version = version if version.startswith("v") else f"v{version}"
    if not RELEASE.fullmatch(version):
        raise Failure(f"--kit {version} is not a release version (MAJOR.MINOR.PATCH)")
    return version, rest


def run_guard(command: str | Path, arguments: list[str]) -> int:
    """Any exit but 0 and 2 maps to 2, which blocks."""
    status = subprocess.run([str(command), *arguments]).returncode
    if status in (0, 2):
        return status
    print(f"epc: the guard exited {status} and fails closed", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    """The guard fails closed wherever its kit fails to run."""
    argv = sys.argv[1:] if argv is None else argv
    guarding = False
    try:
        if argv == ["--version"]:
            return print_version()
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
            managing = " ".join(arguments[:2]) == MANAGE
            tree = kit_tree(Path.cwd(), MANAGE if managing else arguments[0] if arguments else None)
        command = tree / COMMAND
        if guarding:
            return run_guard(command, arguments)
        try:
            os.execv(str(command), [str(command), *arguments])
        except OSError as error:
            raise Failure(f"cannot run {command}: {error.strerror}")
    except (Failure, layout.LayoutError) as error:
        print(f"epc: {error}{' (the guard fails closed)' if guarding else ''}", file=sys.stderr)
        return 2 if guarding else 1
    except OSError as error:  # a version folder write failed
        where = f": {error.filename}" if error.filename else ""
        print(
            f"epc: {error.strerror or error}{where}{' (the guard fails closed)' if guarding else ''}",
            file=sys.stderr,
        )
        return 2 if guarding else 1
    except KeyboardInterrupt:
        return 130
