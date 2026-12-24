"""Tags HEAD as the kit's next release vMAJOR.MINOR.PATCH and prints the tag's name.

Usage: PYTHONPATH=<kit>/lib python3 -m epicycle.release [--major]   (in a checkout holding the
history and tags since the previous release)
  --major   tags the next major whatever the commits (v1.0.0 from 0.x)

Environment: git with a tagger identity.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

from . import commit_message

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
FIRST_VERSION = (0, 1, 0)
FIRST = "First release"
NO_BREAKING = "No breaking changes."
HEADING = re.compile(r"#{1,6}(\s|$)")
NONE = re.compile(r"none\b", re.IGNORECASE)
MAJOR, MINOR, PATCH = range(3)  # the index of the version part a bump raises


class Refusal(Exception):
    """The release stops here; the message says why."""


def git(*args: str) -> str:
    run = subprocess.run(["git", *args], capture_output=True, text=True)
    if run.returncode != 0:
        raise Refusal(f"git {' '.join(args)}: {run.stderr.strip()}")
    return run.stdout


def changes(revisions: str) -> tuple[str, int]:
    """(tag message, bump) of the non-merge commits in revisions.
    A footer ends at a heading too, and one opening with `none` is no note.
    A breaking commit whose footer is missing or malformed gives its header as the note."""
    seen, bump = [], PATCH
    log = git("log", "--no-merges", "--reverse", "--format=%H%x00%B%x00", revisions).split("\0")
    for message in log[1::2]:
        lines = commit_message.message_lines(message, committed=True)
        header = lines[0] if lines else ""
        footers, problems = commit_message.breaking_change(
            ["" if HEADING.match(line) else line for line in lines]
        )
        breaking = commit_message.marks_breaking(header) or any(
            map(commit_message.FOOTER.match, lines[1:])
        )
        parsed = commit_message.HEADER.fullmatch(header)
        if breaking:
            bump = MAJOR
            notes = [header]
            if footers and not problems:
                notes = [f for f in footers if not NONE.match(f)]
            seen += [note for note in notes if note not in seen]
        elif parsed and parsed["type"] == "feat":
            bump = min(bump, MINOR)
    return ("\n".join(f"- {f}" for f in seen) if seen else NO_BREAKING), bump


def next_version(previous: tuple[int, ...], bump: int) -> tuple[int, ...]:
    """A major bump raises the minor while the major is 0."""
    if bump == MAJOR and previous[MAJOR] == 0:
        bump = MINOR
    return previous[:bump] + (previous[bump] + 1,) + (0,) * (PATCH - bump)


def tag_name(version: tuple[int, ...]) -> str:
    return "v" + ".".join(map(str, version))


def previous_release() -> tuple[tuple[int, ...], str | None]:
    """(version, commit) of the highest release tag, or ((), None)."""
    releases = []
    refs = git(
        "for-each-ref", "--format=%(refname:strip=2) %(objectname) %(*objectname)", "refs/tags"
    )
    for line in refs.splitlines():
        name, sha, peeled = (line.split(" ") + [""])[:3]
        match = TAG.fullmatch(name)
        if match:
            releases.append((tuple(int(part) for part in match.groups()), peeled or sha))
    return max(releases, default=((), None))


def release(major: bool) -> str:
    """Annotates the tag with the footers since the previous tag."""
    target = git("rev-parse", "--verify", "HEAD^{commit}").strip()
    version, previous = previous_release()
    if previous == target:
        raise Refusal(f"HEAD is still {tag_name(version)} ({target[:12]}); nothing to release")
    if (
        previous
        and subprocess.run(
            ["git", "merge-base", "--is-ancestor", previous, target], capture_output=True
        ).returncode
        != 0
    ):
        raise Refusal(
            f"HEAD ({target[:12]}) lacks {tag_name(version)} ({previous[:12]}); "
            "release a main that holds the previous release"
        )
    if previous:
        text, bump = changes(f"{previous}..{target}")
        version = (version[MAJOR] + 1, 0, 0) if major else next_version(version, bump)
    else:
        text, version = FIRST, (1, 0, 0) if major else FIRST_VERSION
    tag = tag_name(version)
    git("tag", "--annotate", "--cleanup=verbatim", tag, "--message", text, target)
    return tag


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m epicycle.release", description="Tags HEAD as the kit's next release."
    )
    parser.add_argument(
        "--major",
        action="store_true",
        help="tag the next major whatever the commits (v1.0.0 from 0.x)",
    )
    args = parser.parse_args(argv)
    try:
        print(release(args.major))
    except Refusal as error:
        print(f"release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
