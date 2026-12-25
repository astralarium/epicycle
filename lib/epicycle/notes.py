"""The release notes an update prints: the message of each release tag it moves the pin over."""

from __future__ import annotations

import contextlib
import shutil
import tempfile
from collections.abc import Generator
from pathlib import Path

from . import launcher
from .git import Failure
from .git import git
from .git import run_git


def since(
    releases: launcher.Releases, before: str | None, version: str | None
) -> list[tuple[str, str | None]]:
    """[(release, its notes)] of each release after before up to version, oldest first;
    empty where before is no release or not older."""
    start, end = launcher.release_key(before), launcher.release_key(version)
    if start is None or end is None or start >= end:
        return []
    tags = releases.tags("refs/tags/v*")
    after = [tag for tag in tags if start < launcher.release_order(tag) <= end]
    if not after:
        return []
    scratch = Path(tempfile.mkdtemp(prefix="epicycle-notes."))
    try:
        git("init", "-q", "--bare", cwd=scratch)
        refs = [f"refs/tags/{tag}:refs/tags/{tag}" for tag in after]
        git("fetch", "-q", "--depth=1", "--no-tags", releases.remote, *refs, cwd=scratch)
        return tag_messages(scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def tag_messages(repository: Path) -> list[tuple[str, str | None]]:
    """[(version, message)] per tag, by version; message is None for a lightweight tag."""
    listing = "--format=%(refname:strip=2)%00%(objecttype)%00%(contents)%00%(contents:signature)%00"
    args = ["for-each-ref", "--sort=version:refname", listing, "refs/tags"]
    run = run_git(args, repository, errors="replace")
    if run.returncode != 0:
        raise Failure(f"git for-each-ref: {run.stderr.strip()}")
    fields = run.stdout.split("\0")
    return [
        (name.strip(), text[: len(text) - len(signature)].strip() if kind == "tag" else None)
        for name, kind, text, signature in zip(*(fields[at::4] for at in range(4)))
    ]


@contextlib.contextmanager
def shown(releases: launcher.Releases, before: str | None, version: str | None) -> Generator[None]:
    """Reads since's notes, then prints them once the block ends, a failing block included:
    they name the edits an update needs.
    Notes that cannot be read leave one line in their place."""
    lines = []
    try:
        for release, message in since(releases, before, version):
            lines.append(f"{release}:")
            text = message or "(a lightweight tag: no notes)"
            lines += [f"  {line}" if line else "" for line in text.splitlines()]
        if lines:
            lines.insert(0, f"epc: release notes since {before}; make the edits they name:")
    except (Failure, launcher.Failure, OSError) as error:
        reason = str(error).splitlines()[0]
        lines = [f"epc: note: the release notes of {version} were not read: {reason}"]
    try:
        yield
    finally:
        for line in lines:
            print(line)
