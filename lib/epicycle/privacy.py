"""The private terms no push may hold: the workspace's list, the matcher and the scan of commits."""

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
SEPARATORS = r"[-_. ]"
# Bytes of git's output read at a time.
CHUNK = 1 << 16


class Term(NamedTuple):
    text: str
    pattern: re.Pattern[str]
    path: bool


def hump(text: str, at: int) -> bool:
    """Whether a camel-case word starts at text[at]."""
    before, start = text[at - 1], text[at]
    return start.isupper() and (
        before.islower() or before.isdigit() or before.isupper() and text[at + 1 : at + 2].islower()
    )


def term(text: str) -> Term | None:
    """None for a text holding no word."""
    text = unicodedata.normalize("NFC", text)
    spaced = "".join(" " + char if at and hump(text, at) else char for at, char in enumerate(text))
    words = [word for word in re.split(r"[-_.\s]+", spaced) if word]
    if not words:
        return None
    joined = f"{SEPARATORS}?".join(map(re.escape, words))
    return Term(text, re.compile(joined, re.IGNORECASE), False)


def path_term(path: str) -> Term:
    path = unicodedata.normalize("NFC", path)
    return Term(path, re.compile(re.escape(path), re.IGNORECASE), True)


def edge(text: str, at: int) -> bool:
    """Whether a word may start or end at text[at]."""
    if at in (0, len(text)) or not (text[at - 1].isalnum() and text[at].isalnum()):
        return True
    return hump(text, at)


def holds(term: Term, text: str) -> bool:
    """A path matches as a path prefix: neither inside a longer name nor after one,
    an option's flag such as -L aside."""
    match = term.pattern.search(text)
    while match:
        start, end = match.span()
        if not term.path:
            if edge(text, start) and edge(text, end):
                return True
        elif not re.compile(r"[\w-]|\.[\w-]").match(text, end):
            before = re.search(r"[\w.-]*\Z", text[:start])
            assert before is not None
            if not before[0] or before[0].startswith("-"):
                return True
        match = term.pattern.search(text, start + 1)
    return False


def found(terms: Sequence[Term], text: str) -> list[Term]:
    text = unicodedata.normalize("NFC", text)
    return [term for term in terms if holds(term, text)]


def listed(root: str | Path) -> list[Term] | None:
    """The terms of the list of the workspace at root; None where it holds no list."""
    try:
        text = (Path(root) / LIST).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    lines = (line.split("#", 1)[0].strip() for line in text.splitlines())
    return [held for held in map(term, lines) if held]


def local_paths(*folders: Path) -> list[Term]:
    """A term for each folder, as given and resolved, that lies two or more folders deep."""
    paths = dict.fromkeys(path for folder in folders for path in (folder, folder.resolve()))
    return [path_term(str(path)) for path in paths if len(path.parts) > 2]


def holding(checkout: str | Path) -> Path | None:
    """The workspace holding the primary checkout of checkout, else checkout itself."""
    gitdir = layout.gitdir_of(Path(checkout))
    found = gitdir and layout.find_workspace(layout.common_dir(gitdir))
    return found or layout.find_workspace(checkout)


def terms(root: Path | None) -> list[Term]:
    """The terms of the list of the workspace at root, and the local paths."""
    if root is None:
        return local_paths(Path.home())
    return [*(listed(root) or []), *local_paths(root, Path.home())]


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
    command = ["git", *config.bare_args(checkout), "--no-replace-objects"]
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
) -> list[str]:
    """One line for each private term in the commits of tips that origin, upstream and skipped lack.
    workspace: the root whose list holds the terms; None finds it from checkout."""
    held = terms(workspace or holding(checkout))
    if not tips or not held:
        return []
    revisions = [*tips, "--not", "--remotes=origin", f"--remotes={config.UPSTREAM}", *skipped]
    out: dict[tuple[str, str], str] = {}

    def keep(near: Sequence[Term], place: str, text: str) -> None:
        for term in found(near, text):
            kind = "local path" if term.path else "private term"
            # The first line of a file that holds a term stands for the rest.
            key = (re.sub(r":\d+ in ", " in ", place), term.text)
            out.setdefault(
                key, f"{place} holds the {kind} {term.text!r}; take it out of that commit"
            )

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
        whole = unicodedata.normalize("NFC", decoded(b"\n".join(line for _, line in added)))
        near = [term for term in held if term.pattern.search(whole)]
        if near:
            for at, line in added:
                keep(near, f"{path}:{at} in {commit}", decoded(line))
    return list(out.values())


def refusals(
    checkout: str | Path,
    tips: Sequence[str],
    skipped: Sequence[str] = (),
    workspace: Path | None = None,
) -> list[str]:
    """scan's lines; a list or commits that fail to read give a line too."""
    try:
        return scan(checkout, tips, skipped, workspace)
    except (OSError, UnicodeError, layout.LayoutError) as error:
        return [f"cannot scan for private terms: {error}; fix that, then push again"]


def notice(root: str | Path) -> str:
    """The number of terms the list at root holds, never a term.
    Raises OSError or UnicodeError where the list fails to read."""
    held = listed(root)
    if held is None:
        return f"{LIST} is missing, so a push is scanned for only local paths"
    return f"{LIST} holds {len(held)} private {'term' if len(held) == 1 else 'terms'}"
