"""The installed `epc` command: runs the `bin/epc` of the kit a command takes.

Usage: epc [--kit <version>] <command> [<arguments>]
       epc lock [-h] -- <command> [<arguments>]
       epc --version

Environment: `epc -h` lists each variable.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import environment
from . import layout

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any
    from typing import NoReturn

# The kit this module is in: the installed one for the installed epc.
KIT = Path(__file__).resolve().parents[2]
# A release's file of [{"version", "notes"}] for each release up to its own, newest first.
RELEASES = "releases.json"
COMMAND = Path("bin") / "epc"
# The folder of a release's wheel that holds the kit.
PACKAGE = "epicycle_kit"
WHEEL = re.compile(r"epicycle-(.+)-py3-none-any\.whl")
# The form of the index page, and the bounds of a download's body: bytes and seconds.
INDEX_FORM = "application/vnd.pypi.simple.v1+json"
DOWNLOAD_BYTES = 16 * 1024 * 1024
DOWNLOAD_SECONDS = 60
# The folders a release is written in, beside its place; one older than an hour lost its process.
PLACING = ".placing-"
PLACING_SECONDS = 3600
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
GUARD_WARNING = "epc guard: {error}; the guard passes until the error is fixed"
# vMAJOR.MINOR.PATCH, or with rc<run number> the trial wheel of a release run, on no index.
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:rc([1-9][0-9]*))?")

INSTALLER = environment.INSTALLER.name
REPIN = (
    "run `epc --kit <version> install <version>` at the workspace root, naming a release that runs"
)
REPIN_SOURCE = "set `version` in the epicycle.json of {repo} to a release that exists"
REPIN_REPO = "run `epc update <version>` in a task worktree of {repo}"
OUTSIDE = "runs inside a workspace; run `epc setup`"
HOOK_OUTSIDE = (
    f"{OUTSIDE}, or remove the kit's hooks from this clone: "
    "run `git config --remove-section hook.epc-pre-commit`, "
    "then `git config --remove-section hook.epc-pre-push`"
)
UPGRADE = "run `pipx upgrade epicycle`"
REPAIR = "git records this worktree at another folder; run `git worktree repair` here"


class Failure(Exception):
    """A refusal; the command exits 1."""


class PinFailure(Failure):
    """A pin naming no release that runs."""


class HandOver(Exception):
    """Ends a command that another release has to run, before the command changes anything.

    version  that release
    root     the workspace that pins it; None for a pin of a repo outside one
    fix      what sets another pin
    """

    def __init__(self, version: str, root: Path | None, fix: str) -> None:
        super().__init__(version)
        self.version, self.root, self.fix = version, root, fix


def short(commit: str) -> str:
    return commit[:12]


def release_key(version: object) -> tuple[int, ...] | None:
    """The key that orders releases, a trial ahead of its release; None for no release."""
    match = RELEASE.fullmatch(version) if isinstance(version, str) else None
    if not match:
        return None
    *numbers, trial = match.groups()
    return (*map(int, numbers), *((0, int(trial)) if trial else (1,)))


def release_order(version: object) -> tuple[int, ...]:
    """The release_key of a version already known to be a release."""
    key = release_key(version)
    assert key is not None
    return key


def is_trial(version: str) -> bool:
    match = RELEASE.fullmatch(version)
    return match is not None and match[4] is not None


def own_release(kit: Path | None = None) -> str | None:
    """The release that kit, by default this one, is; None for a checkout."""
    try:
        return json.loads(((kit or KIT) / RELEASES).read_text(encoding="utf-8"))[0]["version"]
    except FileNotFoundError:
        return None


def newer_problem(version: str | None) -> str | None:
    """The refusal of version as a release newer than the installed epc, else None.
    The running kit may be older than that epc, so own_release does not tell."""
    installed = environment.INSTALLED.read()
    held, asked = release_key(installed), release_key(version)
    if held and asked and asked > held:
        return f"{version} is newer than the installed epc, {installed}; {UPGRADE}"
    return None


def refuse_newer(version: str | None) -> None:
    problem = newer_problem(version)
    if problem:
        raise Failure(problem)


class Releases:
    """The kit's releases: the wheels that the index page lists, and the cache of unpacked ones.
    index and cache default to their environment variables.
    own: the release that a copy of this kit serves as, which only the installed command names."""

    def __init__(
        self,
        index: str | None = None,
        cache: str | Path | None = None,
        own: str | None = None,
    ) -> None:
        self.index = index or environment.INDEX.read()
        self.cache = Path(cache) if cache else layout.cache_folder()
        self.own = own

    def read(self, url: str) -> tuple[bytes, str]:
        """(the body at url, the address that served it after any redirect)."""
        import http.client
        import urllib.error
        import urllib.request

        request = urllib.request.Request(url, headers={"Accept": INDEX_FORM})
        end = time.monotonic() + DOWNLOAD_SECONDS
        data = bytearray()
        try:
            with urllib.request.urlopen(request, timeout=DOWNLOAD_SECONDS) as response:
                while chunk := response.read1(65536):
                    data += chunk
                    if len(data) > DOWNLOAD_BYTES:
                        raise ValueError(f"it is larger than {DOWNLOAD_BYTES} bytes")
                    if time.monotonic() > end:
                        raise ValueError(f"it took longer than {DOWNLOAD_SECONDS} seconds")
                return bytes(data), response.geturl()
        # The text of these two can hold a password from a URL.
        except http.client.InvalidURL:
            raise Failure("a URL is not valid") from None
        except urllib.error.HTTPError as error:
            raise Failure(f"HTTP status {error.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise Failure(layout.bare_text(" ".join(str(error).split()))) from None

    @functools.cached_property
    def wheels(self) -> dict[str, tuple[str, str | None, str | bool]]:
        """version -> (URL, SHA-256, yanked: whether, or the reason) of each release's wheel."""
        import urllib.parse

        if "@" in self.index:
            raise Failure(
                f"{environment.INDEX.name} takes no user name or password; "
                "set it to a URL without one, an `@` of its path as `%40`"
            )
        try:
            page, address = self.read(self.index)
        except Failure as error:
            raise Failure(f"cannot read the index {self.index}: {error}") from None
        try:
            data = json.loads(page)
            api = str(data["meta"]["api-version"])
            if api.partition(".")[0] != "1":
                raise Failure(f"the index {self.index} has API version {api}; epc reads version 1")
            return {
                f"v{found[1]}": (
                    urllib.parse.urljoin(address, file["url"]),
                    file["hashes"].get("sha256"),
                    file.get("yanked", False),
                )
                for file in data["files"]
                if (found := WHEEL.fullmatch(file["filename"])) and release_key(f"v{found[1]}")
            }
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Failure(
                f"the index {self.index} is not a project's page in the Simple API's JSON form"
            ) from None

    def newest(self) -> str:
        """The newest release that is neither yanked nor a trial."""
        held = [
            version
            for version, (_, _, yanked) in self.wheels.items()
            if not yanked and not is_trial(version)
        ]
        if not held:
            raise Failure(f"the index {self.index} has no release")
        return max(held, key=release_order)

    def update(self, pinned: str | None) -> str:
        """The release that an update of pinned moves to: the newest, never an older one."""
        newest = self.newest()
        if (release_key(pinned) or ()) > release_order(newest):
            raise Failure(
                f"the pin {pinned} is past {newest}, the newest release of the index {self.index}; "
                f"run `epc update {newest}`"
            )
        return newest

    def folder(self, version: str) -> Path:
        """The release's place in the cache."""
        return self.cache / "kit" / version

    def listed(self, version: str) -> tuple[str, str | None, str | bool]:
        """The release's entry in wheels."""
        if version not in self.wheels:
            raise PinFailure(f"the index {self.index} has no release {version}")
        return self.wheels[version]

    def wheel(self, version: str) -> bytes:
        import hashlib

        url, digest, yanked = self.listed(version)
        if not digest:
            raise Failure(f"the index {self.index} gives no SHA-256 of {version}")
        try:
            data, _ = self.read(url)
        except Failure as error:
            raise Failure(f"cannot fetch {version} from the index {self.index}: {error}") from None
        if hashlib.sha256(data).hexdigest() != digest:
            raise Failure(
                f"the wheel of {version} has another SHA-256 than the index {self.index} gives"
            )
        if yanked:
            reason = f": {' '.join(yanked.split())}" if isinstance(yanked, str) else ""
            print(f"epc: note: {version} is yanked{reason}", file=sys.stderr)
        return data

    def unpack(self, version: str, target: Path) -> None:
        """Writes the release to target, with its lib/ compiled:
        this kit where it is own, else the kit in the release's wheel."""
        if version == self.own:
            copy_kit(KIT, target, "__pycache__")
            compile_library(target)
            return

        import io
        import zipfile
        import zlib

        data = self.wheel(version)
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as wheel:
                for info in wheel.infolist():
                    package, _, inside = info.filename.partition("/")
                    if package != PACKAGE or not inside:
                        continue
                    info.filename = inside
                    path = Path(wheel.extract(info, target))
                    if info.external_attr >> 16 & 0o100:
                        mode = path.stat().st_mode
                        path.chmod(mode | (mode & 0o444) >> 2)  # x for each that may read
        # RuntimeError: an encrypted member, or a compression that zipfile lacks.
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
            raise PinFailure(
                f"the wheel of {version} at the index {self.index} is damaged: {error}"
            ) from None
        if not (target / COMMAND).is_file():
            raise PinFailure(
                f"the wheel of {version} at the index {self.index} has no {PACKAGE}/{COMMAND}"
            )
        compile_library(target)

    def cached(self, version: str) -> Path:
        """The release's folder in the cache, placed where it is missing."""
        return place(self.folder(version), lambda target: self.unpack(version, target))

    def keep_own(self) -> None:
        """Puts own into the cache, where a workspace that pins it
        finds it after an upgrade of the package.
        Silent where the cache cannot be written: a command may run without it."""
        if self.own:
            with contextlib.suppress(OSError):
                self.cached(self.own)


def copy_kit(source: Path, target: Path, *ignored: str) -> None:
    """Copies the kit at source, less the names ignored, to target.
    The owner may write each copy, whatever source's modes, and so may move and delete it."""
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(*ignored))
    for path in (target, *target.rglob("*")):
        path.chmod(path.stat().st_mode | 0o200)


def compile_library(tree: Path) -> None:
    """Writes checked-hash bytecode of tree's lib/ for PATH's python3, which runs tree's scripts.
    Silent: a missing python3 or a failing compile costs a compile at each run."""
    python = shutil.which("python3")
    if not python:
        return
    command = [python, "-I", "-m", "compileall", "-q", "--invalidation-mode", "checked-hash"]
    with contextlib.suppress(OSError):
        subprocess.run([*command, str(tree / "lib")], capture_output=True)


def place(folder: Path, write: Callable[[Path], None]) -> Path:
    """Returns folder where it holds bin/epc.
    Else has write make the release at a path beside folder, then renames it into place:
    of two processes that place one folder at once, one release stays, whole."""
    if (folder / COMMAND).is_file():
        return folder
    folder.parent.mkdir(parents=True, exist_ok=True)
    for left in folder.parent.glob(f"{PLACING}*"):
        with contextlib.suppress(FileNotFoundError):
            if left.stat().st_mtime < time.time() - PLACING_SECONDS:
                shutil.rmtree(left, ignore_errors=True)
    with tempfile.TemporaryDirectory(
        dir=folder.parent, prefix=PLACING, ignore_cleanup_errors=True
    ) as beside:
        made = Path(beside) / "made"
        write(made)
        for last in (False, True):
            try:
                os.rename(made, folder)
                break
            except OSError:
                if (folder / COMMAND).is_file():
                    break
                if last:
                    raise
            # A damaged folder, a file or a link is in the way.
            with contextlib.suppress(FileNotFoundError):
                os.rename(folder, Path(beside) / "damaged")
    return folder


def version_folder(folder: str | Path, version: str, releases: Releases | None = None) -> Path:
    """Returns folder, a copy of the cached release where it lacks bin/epc."""
    releases = releases or Releases()

    def write(target: Path) -> None:
        try:
            cached = releases.cached(version)
        except OSError:  # a cache that cannot be written
            releases.unpack(version, target)
        else:
            copy_kit(cached, target)

    return place(Path(folder), write)


def workspace_release(
    workspace: layout.Workspace, version: str | None, releases: Releases | None = None
) -> Path:
    if not isinstance(version, str) or not RELEASE.fullmatch(version):
        raise PinFailure(f"{version!r} is not a release version (vMAJOR.MINOR.PATCH)")
    refuse_newer(version)
    return version_folder(Path(workspace.root) / layout.VERSIONS / version, version, releases)


def pinned_release(
    workspace: layout.Workspace,
    version: str | None,
    repo: str | None = None,
    releases: Releases | None = None,
) -> Path:
    """workspace_release of the version that repo pins, else the workspace;
    refuses a pin that names no release that runs, with the command that sets another."""
    try:
        return workspace_release(workspace, version, releases)
    except PinFailure as error:
        fix = REPIN_REPO.format(repo=repo) if repo else REPIN
        raise PinFailure(f"{error}; {fix}") from None


def pinned_version(config: dict[str, Any]) -> str | None:
    """None where config's version is missing, empty or no string."""
    version = config.get("version")
    return version if isinstance(version, str) and version else None


def read_pin(root: str | Path) -> str | None:
    """The version root's config pins.
    None where the config fails to read; the running kit reports that."""
    try:
        data = layout.read_config(root) or {}
    except layout.LayoutError:
        data = {}
    return pinned_version(data)


def is_own_kit(root: Path | None) -> bool:
    return (
        root is not None
        and (root / COMMAND).is_file()
        and (root / layout.CONFIG).is_file()
        and read_pin(root) is None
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


def kit_primary(workspace: layout.Workspace) -> Path:
    """The first listed primary checkout of the kit;
    one whose epicycle.json wrongly pins a version counts only where no other is there."""
    held = [layout.path(workspace, repo) for repo in workspace.repos]
    held = [
        root for root in held if all((root / name).is_file() for name in (COMMAND, layout.CONFIG))
    ]
    if not held:
        raise Failure(
            f"{workspace.root / layout.CONFIG} pins {layout.MAIN}, and no primary checkout holds "
            f"{COMMAND} and {layout.CONFIG}"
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


def guard_tree(directory: str | Path) -> Path | None:
    """The workspace's pinned tree; outside a workspace, this kit.
    Reads only from disk.
    None where the guard passes: a workspace whose config or pin fails,
    with a warning on stderr."""
    try:
        root = layout.find_workspace(Path(directory).resolve())
        if root is None:
            return KIT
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


def epc_argv() -> list[str]:
    """The command prefix running epc: PATH's, else this tree's."""
    found = shutil.which("epc")
    return [found] if found else [sys.executable, str(KIT / COMMAND)]


def kit_tree(directory: str | Path, command: str | None, releases: Releases | None = None) -> Path:
    """The kit tree whose `bin/epc` runs command in directory; fetches a missing version folder.
    Outside a workspace, and in one that pins nothing, this kit.
    A listed repo's checkout picks it for its hooks: by its pin,
    or in a workspace that pins main, as its own tree where the repo is the kit's."""
    directory = Path(directory).resolve()
    found = hook_place(directory) if command == HOOK else None
    if command == HOOK and found is None:
        raise Failure(HOOK_OUTSIDE)
    root = found.workspace.root if found else layout.find_workspace(directory)
    if root is None:
        return KIT
    workspace = layout.read_workspace(root)
    picking = found.root if found and found.repo else None
    if workspace.version == layout.MAIN:
        primary = kit_primary(workspace)
        own = picking if found and found.repo == primary.name else None
        return own if own and is_own_kit(own) else primary
    if found and picking:
        pinned = read_pin(picking)
        if pinned:
            return pinned_release(workspace, pinned, found.repo, releases)
    if not workspace.version:
        return KIT
    return pinned_release(workspace, workspace.version, releases=releases)


def follow(version: str | None, root: Path | None, fix: str) -> None:
    """Has the release version run the command where the running kit is another:
    raises HandOver, which takes root and fix.
    No release, as `main` or no pin, changes nothing."""
    if version and release_key(version):
        refuse_newer(version)
        if version != own_release():
            raise HandOver(version, root, fix)


def handing_over(run: Callable[[], int]) -> int:
    """The result of run.
    Where run raises HandOver, the release it names runs this process's command in its place:
    that kit is the release pinned, so it hands over to no other."""
    try:
        return run()
    except HandOver as found:
        pinned = found
    version = pinned.version
    try:
        held = version_tree(pinned.root, version) if pinned.root else None
        tree = held or Releases().cached(version)
        if own_release(tree) != version:
            raise PinFailure(f"the kit {tree} is not the release {version}")
    except PinFailure as error:
        raise PinFailure(f"{error}; {pinned.fix}") from None
    except OSError as error:
        raise Failure(
            f"cannot place {version} in the cache: {error}; "
            f"set {environment.CACHE.name} to a folder you can write"
        ) from None
    run_kit(tree, sys.argv[1:])


def run_kit(tree: Path, arguments: list[str]) -> NoReturn:
    """Runs the bin/epc of tree in this process's place."""
    command = tree / COMMAND
    sys.stdout.flush()
    try:
        os.execv(str(command), [str(command), *arguments])
    except OSError as error:
        raise Failure(f"cannot run {command}: {error.strerror}") from None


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
        releases = Releases(own=own_release())
        environment.INSTALLED.write(releases.own or "")
        if not guarding:
            releases.keep_own()
        if version:
            refuse_newer(version)
            tree = releases.cached(version)
        else:
            tree = kit_tree(Path.cwd(), arguments[0] if arguments else None, releases)
        if guarding:
            return run_guard(tree / COMMAND, arguments)
        run_kit(tree, arguments)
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
