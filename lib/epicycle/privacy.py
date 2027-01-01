"""The private terms no push or host write may add: the workspace's list, its matcher and scans."""

from __future__ import annotations

import contextlib
import io
import itertools
import os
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

LIST = f"{layout.LOCAL}/private-terms"
# Bytes of git's output read at a time.
CHUNK = 1 << 16
# Ends the place of each name and email.
IDENTITY = " (from `git config user.name` and `user.email`)"
# A commit's hash, author, committer and message, for messages_and_paths.
NAMES_FORMAT = "--format=%x01%H%n%an <%ae>%n%cn <%ce>%n%B"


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
    if not root:
        return []
    path = root / LIST
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        # Only a list that is not there counts as none.
        dangles = path.is_symlink() or (path.parent.is_symlink() and not path.parent.exists())
        if isinstance(error, FileNotFoundError) and not dangles:
            return []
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


class Given(str):
    """The name of a file a command was given, holding what its one read gave, bytes or error,
    so that the scan and the command share it: a pipe reads once, and a file can change."""

    def __init__(self, name: str) -> None:
        self.held: bytes | OSError | ValueError
        try:
            self.held = Path(name).read_bytes()
        except (OSError, ValueError) as error:
            self.held = error


def read_given(name: str | Path) -> str:
    """The text of the file name, UTF-8 with each newline as \n.
    Raises what Path.read_text raises, for a Given from its one read."""
    if not isinstance(name, Given):
        return Path(name).read_text(encoding="utf-8")
    if not isinstance(name.held, bytes):
        raise name.held
    return io.TextIOWrapper(io.BytesIO(name.held), encoding="utf-8").read()


def decoded(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def maker(role: str, made: str) -> str:
    """The place of a name and email: role is author, committer or tagger."""
    return f"the {role} of {made}{IDENTITY}"


def tag_texts(place: str, tag: str) -> Iterator[tuple[str, str]]:
    """(place, text) of the tagger, and of the name and message, of a tag object."""
    head, _, message = tag.partition("\n\n")
    for tagger in re.findall(r"^tagger (.*>)", head, re.MULTILINE):
        yield maker("tagger", place), tagger
    name = "".join(re.findall(r"^tag (.*)", head, re.MULTILINE))
    yield place, f"{name}\n{message}"


def raw_texts(out: bytes) -> Iterator[tuple[str, str]]:
    """(place, text) in `log -z --format=raw --encoding=none` of each signed tag that a merge
    holds whole, and of each commit that names an encoding, read as UTF-8 and in that encoding."""
    commits = []
    for data in out.split(b"\0"):
        commits.append(decoded(data))
        if encoding := re.search(rb"^encoding (.+)", data.partition(b"\n\n")[0], re.MULTILINE):
            # A name that python does not know leaves the reading as UTF-8.
            with contextlib.suppress(LookupError, ValueError):
                commits.append(data.decode(decoded(encoding[1]), "replace"))
    for commit in commits:
        head, _, message = commit.partition("\n\n")
        made = commit[7:19]
        for tag in re.findall(r"^mergetag (.*(?:\n .*)*)", head, re.MULTILINE):
            yield from tag_texts(f"the tag merged in {made}", tag.replace("\n ", "\n"))
        if re.search(r"^encoding ", head, re.MULTILINE):
            for role, identity in re.findall(r"^(author|committer) (.*>)", head, re.MULTILINE):
                yield maker(role, made), identity
            yield f"the message of {made}", message


def messages_and_paths(out: bytes) -> Iterator[tuple[str, str]]:
    """(place, text) of each author, committer, message and added path in `log -z --name-status`
    with NAMES_FORMAT; a combined status adds a path where no parent held it."""
    fields = iter(out.split(b"\0"))
    commit = ""
    for field in fields:
        if field.startswith(b"\x01"):
            head, author, committer, message = field[1:].split(b"\n", 3)
            commit = head.decode()[:12]
            yield maker("author", commit), decoded(author)
            yield maker("committer", commit), decoded(committer)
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
    command += ["-c", "core.quotePath=false", "-c", "advice.graftFileDeprecated=false"]
    command += ["log", "--no-color", "--no-show-signature"]
    command += ["--encoding=UTF-8", "--root", "-M", "--no-relative", "--ignore-submodules=none"]
    command += [*options, *revisions, "--"]
    # The scan reads each commit's own parents.
    env = {**config.project_env(), "GIT_GRAFT_FILE": os.devnull}
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(
            command, cwd=checkout, stdout=subprocess.PIPE, stderr=errors, env=env
        ) as run:
            assert run.stdout is not None
            yield from read(run.stdout)
        if run.returncode != 0:
            errors.seek(0)
            raise OSError(" ".join(decoded(errors.read()).split()))


def added_files(lines: Iterable[bytes]) -> Iterator[tuple[str, str, list[tuple[int, bytes]]]]:
    """(commit, path, numbered added lines) of each file in
    `log -p --diff-merges=separate --unified=0 --format=%x00%H %P`.
    A merge adds the lines that its diff with each parent adds.
    A file whose added lines hold a NUL is binary and left out."""
    commit, path = "", b""
    parents, number, hunks = 1, 0, False
    added: dict[int, bytes] = {}
    # For each path of the commit: its diffs that add lines, and the lines that all of them add.
    files: dict[bytes, tuple[int, dict[int, bytes]]] = {}
    for line in itertools.chain(lines, [b"\0"]):
        if line.startswith((b"\0", b"diff ")):
            if added:
                diffs, common = files.get(path, (0, added))
                files[path] = diffs + 1, {at: text for at, text in common.items() if at in added}
            added, hunks = {}, False
            if line.startswith(b"\0"):
                made, *above = line[1:].decode().split() or [""]
                if made[:12] != commit:
                    for name, (diffs, common) in files.items():
                        if diffs == parents and not any(b"\0" in text for text in common.values()):
                            yield commit, decoded(name), list(common.items())
                    commit, parents, files = made[:12], max(len(above), 1), {}
        elif line.startswith(b"@@"):
            number = int(re.findall(rb"\+(\d+)", line)[0])
            hunks = True
        elif not hunks:
            if line.startswith(b"+++ "):
                path = line[4:].rstrip(b"\t").replace(b"b/", b"", 1)
        elif not line.startswith((b"-", b"\\")):
            if line.startswith(b"+"):
                added[number] = line[1:]
            number += 1


def scan(
    checkout: str | Path,
    tips: Sequence[str],
    skipped: Iterable[str] = (),
    workspace: Path | None = None,
    named: Iterable[tuple[str, str]] = (),
    remotes: Sequence[str] = ("origin", config.UPSTREAM),
) -> list[str]:
    """One line for each private term in the commits of tips
    that the tracking refs of remotes and the revisions skipped lack.
    skipped and named are read only where the workspace has terms and tips are given.
    workspace: the root whose list holds the terms; None finds it from checkout.
    named: (place, text) of further text to scan."""
    held = listed(workspace or holding(checkout))
    if not tips or not held:
        return []
    revisions = [*tips, "--not", *(f"--remotes={name}" for name in remotes), *skipped]
    out: dict[tuple[str, str], str] = {}

    def keep(near: Sequence[Term], place: str, text: str) -> None:
        for term in found(near, text):
            # The first line of a file that holds a term stands for the rest,
            # and so does the first commit or tag of an identity in its role.
            if place.endswith(IDENTITY):
                same = f"{place.partition(' of ')[0]} {text}"
            else:
                same = re.sub(r":\d+ in ", " in ", place)
            key = (same, term.text)
            out.setdefault(key, f"{place} has the private term {term.text!r}")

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
        NAMES_FORMAT,
    )
    raw = log(checkout, revisions, chunks, "-z", "--format=raw", "--encoding=none")
    texts = itertools.chain(messages_and_paths(b"".join(names)), raw_texts(b"".join(raw)))
    for place, text in texts:
        keep(held, place, text)
    patch = log(
        checkout,
        revisions,
        lines_of,
        "-p",
        "--diff-merges=separate",
        "--text",
        "--unified=0",
        "--no-textconv",
        "--submodule=short",
        "--dst-prefix=b/",
        "--format=%x00%H %P",
    )
    for commit, path, added in added_files(patch):
        # One pass over the file drops the terms no line of it can hold, which most are.
        near = found(held, decoded(b"\n".join(line for _, line in added)))
        if near:
            for at, line in added:
                keep(near, f"{path}:{at} in {commit}", decoded(line))
    # One identity can have two readings, which print the same.
    return list(dict.fromkeys(out.values()))


def refusals(
    checkout: str | Path,
    tips: Sequence[str],
    fix: str,
    then: str = "",
    skipped: Iterable[str] = (),
    workspace: Path | None = None,
    named: Iterable[tuple[str, str]] = (),
    remotes: Sequence[str] = ("origin", config.UPSTREAM),
) -> list[str]:
    """scan's lines and after them one line, fix and then; [] where scan finds nothing.
    A list or commits that fail to read give one line, ending in then."""
    try:
        found = scan(checkout, tips, skipped, workspace, named, remotes)
    except (OSError, layout.LayoutError) as error:
        found, fix = [], f"cannot scan for private terms: {error}; fix that"
    else:
        if not found:
            return []
    return [*found, ", ".join(filter(None, [fix, then]))]
