"""The release notes an update prints: those of each release it moves the pin past."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Generator
from pathlib import Path

from . import launcher

# A release's file of [{"version", "notes"}] for each release up to its own, newest first.
RELEASES = "releases.json"


def since(kit: Path, before: str | None, version: str | None) -> list[tuple[str, str]]:
    """[(release, its notes)] of each release after before up to version, oldest first,
    from the kit folder of version; empty where before is not a release or not older."""
    start, end = launcher.release_key(before), launcher.release_key(version)
    if start is None or end is None or start >= end:
        return []
    return [
        (entry["version"], entry["notes"])
        for entry in reversed(json.loads((kit / RELEASES).read_text(encoding="utf-8")))
        if start < (launcher.release_key(entry["version"]) or ()) <= end
    ]


@contextlib.contextmanager
def shown(kit: Path, before: str | None, version: str | None) -> Generator[None]:
    """Reads since's notes, then prints them once the block ends, a failing block included:
    they name the edits an update needs.
    Notes that cannot be read leave one line in their place."""
    lines = []
    try:
        for release, text in since(kit, before, version):
            lines.append(f"{release}:")
            lines += [f"  {line}" if line else "" for line in text.splitlines()]
        if lines:
            lines.insert(0, f"epc: release notes since {before}; make the edits they name:")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        lines = [f"epc: note: the release notes of {version} were not read: {error}"]
    try:
        yield
    finally:
        for line in lines:
            print(line)
