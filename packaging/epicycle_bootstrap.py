"""The installed `epicycle` command: runs the kit's `bin/epicycle` with the given arguments.

Usage: epicycle [--kit <version>] <command> [<arguments>]   (`ecy` is the same command)

  Inside a checkout holding `.epicycle/`, runs that copy's `bin/epicycle`, the pinned version.
  Elsewhere, and for `clone` and `convert` everywhere, runs the `bin/epicycle` of the newest
  release on the kit's remote. `--kit <version>` runs that release's instead, everywhere.
  A release is a tag vMAJOR.MINOR.PATCH; a <version> of 1.2.3 names v1.2.3.

Environment: EPICYCLE_REMOTE (git URL of the kit), EPICYCLE_ARCHIVE (archive URL with
{commit}), EPICYCLE_CACHE (archive cache directory), as `bin/epicycle` reads them.
"""

import contextlib
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

REMOTE = "https://github.com/astralarium/epicycle.git"
ARCHIVE = "https://github.com/astralarium/epicycle/archive/{commit}.tar.gz"
KIT_DIR = ".epicycle"
COMMAND = "bin/epicycle"
# The kit files `bin/epicycle` runs with, as its hand-off copies them.
TAKEN = ("bin/", "lib/")
# Commands the newest kit runs, inside a checkout too.
NEWEST_KIT = ("clone", "convert")
RELEASE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT = re.compile(r"[0-9a-f]{40}")


class Failure(Exception):
    """A refusal with its reason; the command exits 1."""


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def pinned_command():
    """The checkout's `.epicycle/bin/epicycle`, if the current directory is in one holding it."""
    run = git("rev-parse", "--show-toplevel")
    if run.returncode != 0 or not run.stdout.strip():
        return None
    command = Path(run.stdout.strip()) / KIT_DIR / COMMAND
    return command if command.is_file() else None


def release_key(version):
    return tuple(int(part) for part in RELEASE.fullmatch(version).groups())


class Releases:
    """The kit remote's release tags and commit archives, cached as `bin/epicycle` caches them."""

    def __init__(self):
        self.remote = os.environ.get("EPICYCLE_REMOTE") or REMOTE
        self.archive = os.environ.get("EPICYCLE_ARCHIVE") or ARCHIVE
        cache = os.environ.get("EPICYCLE_CACHE")
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        self.cache = Path(cache) if cache else Path(base) / "epicycle"

    def tags(self, *patterns):
        """{version: commit} of the remote's release tags matching patterns, annotated tags peeled."""
        run = git("ls-remote", "--tags", self.remote, *patterns)
        if run.returncode != 0:
            raise Failure(f"cannot list the tags of {self.remote}: {run.stderr.strip()}")
        refs = dict(reversed(line.split("\t")) for line in run.stdout.splitlines() if "\t" in line)
        tags = {ref[len("refs/tags/"):]: refs.get(f"{ref}^{{}}", sha)
                for ref, sha in refs.items() if not ref.endswith("^{}")}
        return {version: commit for version, commit in tags.items() if RELEASE.fullmatch(version)}

    def newest(self):
        tags = self.tags("refs/tags/v*")
        if not tags:
            raise Failure(f"{self.remote} has no release (vMAJOR.MINOR.PATCH tag)")
        version = max(tags, key=release_key)
        self.store(self.tag_entry(version), tags[version].encode())
        return tags[version]

    def tag_entry(self, version):
        return f"{hashlib.sha256(self.remote.encode()).hexdigest()[:16]}-{version}.commit"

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
            raise Failure(f"{self.remote} has no tag {version}")
        self.store(name, commit.encode())
        return commit

    def files(self, commit):
        """The kit files of a commit's archive; a cached archive that fails to read is downloaded
        again, and a download is cached once it reads."""
        path = self.cache / f"{commit}.tar.gz"
        if path.is_file():
            try:
                return read_archive(path.read_bytes(), commit)
            except (Failure, OSError):
                with contextlib.suppress(OSError):
                    path.unlink()
        url = self.archive.format(commit=commit)
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                data = response.read()
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise Failure(f"cannot download {url}: {error}")
        files = read_archive(data, commit)
        self.store(f"{commit}.tar.gz", data)
        return files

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


def read_archive(data, commit):
    """{kit path: (executable, bytes)} of the `bin/` and `lib/` files in a commit archive, its top
    directory dropped."""
    files = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for member in tar:
                parts = member.name.split("/")[1:]
                if not parts or parts == [""] or member.isdir():
                    continue
                if any(p in ("", ".", "..") for p in parts) or member.name.startswith("/"):
                    raise Failure(f"archive of {commit[:12]} holds an unsafe path: {member.name}")
                path = "/".join(parts)
                if member.isreg() and path.startswith(TAKEN):
                    files[path] = (bool(member.mode & 0o100), tar.extractfile(member).read())
            stamped = tar.pax_headers.get("comment")
    except tarfile.TarError as error:
        raise Failure(f"archive of {commit[:12]} is unreadable: {error}")
    if stamped and stamped != commit:
        raise Failure(f"archive for {commit[:12]} holds commit {stamped[:12]}")
    if COMMAND not in files:
        raise Failure(f"the kit at {commit[:12]} holds no {COMMAND}")
    return files


def run_release(version, arguments):
    """Runs a release's `bin/epicycle`, the newest for version None, from a temporary copy."""
    releases = Releases()
    commit = releases.resolve(version) if version else releases.newest()
    files = releases.files(commit)
    scratch = Path(tempfile.mkdtemp(prefix="epicycle-kit."))
    try:
        for path, (executable, data) in files.items():
            target = scratch / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o755 if executable else 0o644)
        code = subprocess.run([str(scratch / COMMAND), *arguments]).returncode
        return 128 - code if code < 0 else code  # a signal's exit code, as a shell reports it
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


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


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        version, arguments = split_kit(argv)
        newest_kit = bool(arguments) and arguments[0] in NEWEST_KIT
        pinned = None if version or newest_kit else pinned_command()
        if pinned:
            try:
                os.execv(str(pinned), [str(pinned), *arguments])
            except OSError as error:
                raise Failure(f"cannot run {pinned}: {error.strerror}")
        return run_release(version, arguments)
    except Failure as error:
        print(f"epicycle: {error}", file=sys.stderr)
        return 1
    except OSError as error:  # git missing, a temporary copy failing to write
        where = f": {error.filename}" if error.filename else ""
        print(f"epicycle: {error.strerror or error}{where}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
