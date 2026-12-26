"""The private terms no push or host write may add: the workspace's list, its matcher and scans."""

from __future__ import annotations

import itertools
import re
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path
from typing import IO
from typing import NamedTuple

from . import config
from . import layout

LIST = f"{layout.VERSIONS}/private-terms"
# Bytes of git's output read at a time.
CHUNK = 1 << 16


class Term(NamedTuple):
    text: str
    pattern: re.Pattern[str]  # to search composed text


def composed(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def term(text: str) -> Term:
    name = composed(text)
    literal = re.escape(name)
    # A term's end that is a letter or digit must not run on into another.
    # The literal leads the pattern, which lets re skip through the text to it.
    before = rf"(?<![^\W_]{literal})" if name[0].isalnum() else ""
    after = r"(?![^\W_])" if name[-1].isalnum() else ""
    return Term(text, re.compile(literal + before + after, re.IGNORECASE))


def found(terms: Sequence[Term], text: str) -> list[Term]:
    text = composed(text)
    return [term for term in terms if term.pattern.search(text)]


def named(terms: Sequence[Term]) -> str:
    listing = ", ".join(repr(term.text) for term in terms)
    return f"the private term{'s' if len(terms) > 1 else ''} {listing}"


def listed(root: Path | None) -> list[Term]:
    """The terms of the list of the workspace at root; none without a workspace or a list.
    A # opens a comment at the start of a line or after a space."""
    try:
        text = (root / LIST).read_text(encoding="utf-8-sig") if root else ""
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as error:
        reason = error.strerror if isinstance(error, OSError) else "it is not UTF-8 text"
        raise layout.LayoutError(f"cannot read {root}/{LIST}: {reason}") from None
    lines = (re.sub(r"(?<!\S)#.*", "", line).strip() for line in text.splitlines())
    return [term(line) for line in lines if line]


def holding(checkout: str | Path) -> Path | None:
    """The workspace holding the primary checkout of checkout, else checkout itself."""
    gitdir = layout.gitdir_of(layout.checkout_root(checkout) or Path(checkout))
    found = gitdir and layout.find_workspace(layout.common_dir(gitdir))
    return found or layout.find_workspace(checkout)


def file_text(name: str) -> str:
    """The text of the file an argument names; empty where it fails to read,
    and for standard input and a pipe, which the command could not read again."""
    try:
        path = Path(name).absolute()
        if name == "-" or path.is_relative_to("/dev") or not path.is_file():
            return ""
        return path.read_text("utf-8", "replace")
    except (OSError, ValueError):
        return ""


def decoded(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def messages_and_paths(out: bytes) -> Iterator[tuple[str, str]]:
    """(place, text) of each message and added path in `log -z --name-status --format=%x01%H%n%B`;
    a combined status adds a path where no parent held it."""
    fields = iter(out.split(b"\0"))
    commit = ""
    for field in fields:
        if field.startswith(b"\x01"):
            head, _, message = field[1:].partition(b"\n")
            commit = head.decode()[:12]
            yield f"the message of {commit}", decoded(message)
            continue
        status = decoded(field.lstrip(b"\n"))
        if not status:
            continue
        path = decoded(next(fields))
        if status[1:].isdigit() and status[0] in "RC":
            path = decoded(next(fields))
        if set(status.rstrip("0123456789")) <= set("ARC"):
            yield f"the file name {path!r} in {commit}", path


def lines_of(stream: IO[bytes]) -> Iterator[bytes]:
    """The lines of stream. A line holding a NUL past its first byte may be cut after the NUL."""
    while line := stream.readline(CHUNK):
        parts, piece = [line], line
        cut = b"\0" in line[1:]
        while piece and not piece.endswith(b"\n"):
            piece = stream.readline(CHUNK)
            if not cut:
                parts.append(piece)
                cut = b"\0" in piece
        yield b"".join(parts).rstrip(b"\n")


def chunks(stream: IO[bytes]) -> Iterator[bytes]:
    """The bytes of stream, whole."""
    while chunk := stream.read(CHUNK):
        yield chunk


def log(
    checkout: str | Path,
    revisions: Sequence[str],
    read: Callable[[IO[bytes]], Iterator[bytes]],
    *options: str,
) -> Iterator[bytes]:
    """git log's output as read yields it. Raises OSError after the last where git failed."""
    command = ["git", "--no-replace-objects"]
    command += ["-c", "core.quotePath=false", "log", "--no-color", "--no-show-signature"]
    command += ["--encoding=UTF-8", "--root", "-M", *options, *revisions, "--"]
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(
            command, cwd=checkout, stdout=subprocess.PIPE, stderr=errors, env=config.project_env()
        ) as run:
            assert run.stdout is not None
            yield from read(run.stdout)
        if run.returncode != 0:
            errors.seek(0)
            raise OSError(" ".join(decoded(errors.read()).split()))


def added_files(lines: Iterable[bytes]) -> Iterator[tuple[str, str, list[tuple[int, bytes]]]]:
    """(commit, path, numbered added lines) of each file in `log -p --cc --unified=0
    --format=%x00%H`; a combined diff adds the lines no parent held.
    A file whose added lines hold a NUL is binary and left out."""
    commit = path = ""
    parents = number = 0
    added: list[tuple[int, bytes]] = []
    binary = False
    for line in itertools.chain(lines, [b"diff "]):
        if line.startswith((b"\0", b"diff ")):
            if added:
                yield commit, path, added
            added, parents, binary = [], 0, False
            if line.startswith(b"\0"):
                commit = line[1:13].decode()
        elif line.startswith(b"@@"):
            marks, ranges = line.split(b" ", 1)
            parents = len(marks) - 1
            number = int(re.findall(rb"\+(\d+)", ranges.split(marks)[0])[-1])
        elif not parents:
            if line.startswith(b"+++ "):
                path = decoded(line[4:].rstrip(b"\t")).replace("b/", "", 1)
        elif not line.startswith(b"\\") and b"-" not in line[:parents]:
            if line[:parents] == b"+" * parents and not binary:
                if b"\0" in line:
                    added, binary = [], True
                else:
                    added.append((number, line[parents:]))
            number += 1


def scan(
    checkout: str | Path,
    tips: Sequence[str],
    skipped: Sequence[str] = (),
    workspace: Path | None = None,
    named: Iterable[tuple[str, str]] = (),
) -> list[str]:
    """One line for each private term in the commits of tips that origin, upstream and skipped lack.
    workspace: the root whose list holds the terms; None finds it from checkout.
    named: (place, text) of further text to scan."""
    held = listed(workspace or holding(checkout))
    if not tips or not held:
        return []
    revisions = [*tips, "--not", "--remotes=origin", f"--remotes={config.UPSTREAM}", *skipped]
    out: dict[tuple[str, str], str] = {}

    def keep(near: Sequence[Term], place: str, text: str) -> None:
        for term in found(near, text):
            # The first line of a file that holds a term stands for the rest.
            key = (re.sub(r":\d+ in ", " in ", place), term.text)
            out.setdefault(key, f"{place} holds the private term {term.text!r}")

    for place, text in named:
        keep(held, place, text)
    # -z ends a path with a NUL, so the names are read whole, which lines_of would cut.
    names = log(
        checkout,
        revisions,
        chunks,
        "-c",
        "-z",
        "--name-status",
        "--format=%x01%H%n%B",
        "--no-textconv",
    )
    for place, text in messages_and_paths(b"".join(names)):
        keep(held, place, text)
    patch = log(
        checkout,
        revisions,
        lines_of,
        "-p",
        "--cc",
        "--text",
        "--unified=0",
        "--no-ext-diff",
        "--no-textconv",
        "--submodule=short",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--format=%x00%H",
    )
    for commit, path, added in added_files(patch):
        # One pass over the file drops the terms no line of it can hold, which most are.
        near = found(held, decoded(b"\n".join(line for _, line in added)))
        if near:
            for at, line in added:
                keep(near, f"{path}:{at} in {commit}", decoded(line))
    return list(out.values())


def refusals(
    checkout: str | Path,
    tips: Sequence[str],
    fix: str,
    then: str = "",
    skipped: Sequence[str] = (),
    workspace: Path | None = None,
    named: Iterable[tuple[str, str]] = (),
) -> list[str]:
    """scan's lines and after them one line, fix and then; [] where scan finds nothing.
    A list or commits that fail to read give one line, ending in then."""
    try:
        found = scan(checkout, tips, skipped, workspace, named)
    except (OSError, layout.LayoutError) as error:
        found, fix = [], f"cannot scan for private terms: {error}; fix that"
    else:
        if not found:
            return []
    return [*found, ", ".join(filter(None, [fix, then]))]
