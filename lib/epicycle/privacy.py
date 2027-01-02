"""The private terms no push or host write may add: the workspace's list, its matcher and scans."""

from __future__ import annotations

import codecs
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
from collections.abc import Mapping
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


# What stands between two words of a term: white space, with one line break at most,
# and after a break what opens the line, such as `//`, `#` or `>`.
GAP = r"(?:[^\S\n]+|[^\S\n]*\n[^\w\n]*)"


class Hunks(NamedTuple):
    """What the diffs of one file with each parent show of the new file."""

    lines: dict[int, bytes]
    # For each parent, what its diff changes: 2n is line n, which it adds, and 2n-1 the place
    # before line n, where it removes lines; without unchanged lines, git names the line before.
    # Empty for a file read whole.
    changes: list[set[int]]


class Term(NamedTuple):
    text: str
    pattern: re.Pattern[str]  # to search composed text


def composed(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def term(text: str) -> Term:
    """The matcher of text, whose white space matches GAP."""
    name = composed(text)
    head, *words = map(re.escape, name.split())
    # A term's end that is a letter or digit must not run on into another.
    # The literal leads the pattern, which lets re skip through the text to it.
    before = rf"(?<![^\W_]{head})" if name[0].isalnum() else ""
    after = r"(?![^\W_])" if name[-1].isalnum() else ""
    rest = GAP.join(["", *words])
    return Term(text, re.compile(head + before + rest + after, re.IGNORECASE))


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
        # Only a list that is not there counts as none, and a link to nothing is there.
        if isinstance(error, FileNotFoundError) and not (
            path.is_symlink() or (path.parent.is_symlink() and not path.parent.exists())
        ):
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


def lossy(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def readings(data: bytes) -> list[str]:
    """The texts of data to search for terms: a second one where data is not UTF-8,
    which reads each such line as Latin-1. Each has the lines of data."""
    text = lossy(data)
    if "\ufffd" not in text:
        return [text]
    lines = ((lossy(line), line) for line in data.split(b"\n"))
    latin = (line.decode("latin-1") if "\ufffd" in read else read for read, line in lines)
    return [text, "\n".join(latin)]


def decoded(data: bytes) -> str:
    """The readings of data as one text."""
    return "\0".join(readings(data))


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
        commits += readings(data)
        if encoding := re.search(rb"^encoding (.+)", data.partition(b"\n\n")[0], re.MULTILINE):
            # A name that python does not know leaves the reading as UTF-8.
            with contextlib.suppress(LookupError, ValueError):
                commits.append(data.decode(lossy(encoding[1]), "replace"))
    for commit in commits:
        head, _, message = commit.partition("\n\n")
        made = commit[7:19]
        for tag in re.findall(r"^mergetag (.*(?:\n .*)*)", head, re.MULTILINE):
            yield from tag_texts(f"the tag merged in {made}", tag.replace("\n ", "\n"))
        if re.search(r"^encoding ", head, re.MULTILINE):
            for role, identity in re.findall(r"^(author|committer) (.*>)", head, re.MULTILINE):
                yield maker(role, made), identity
            yield f"the message of {made}", message


def messages_and_paths(out: bytes, paths: dict[str, set[bytes]]) -> Iterator[tuple[str, str]]:
    """(place, text) of each author, committer, message and added path in `log -z --name-status`
    with NAMES_FORMAT; a combined status adds a path where no parent held it.
    Fills paths with the paths of each merge that differ from each parent."""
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
        status = lossy(field.lstrip(b"\n"))
        if not status:
            continue
        path = next(fields)
        if status[1:].isdigit() and status[0] in "RC":
            path = next(fields)
        if len(status.rstrip("0123456789")) > 1:  # a letter for each parent
            paths.setdefault(commit, set()).add(path)
        if set(status.rstrip("0123456789")) <= set("ARC"):
            yield f"the file name {lossy(path)!r} in {commit}", decoded(path)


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


def output(
    checkout: str | Path, args: Sequence[str], read: Callable[[IO[bytes]], Iterator[bytes]]
) -> Iterator[bytes]:
    """git's output as read yields it. Raises OSError after the last where git failed."""
    command = ["git", "--no-replace-objects", *args]
    # The scan reads each commit's own parents.
    env = {**config.project_env(), "GIT_GRAFT_FILE": os.devnull}
    # It would win over --unified.
    env.pop("GIT_DIFF_OPTS", None)
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(
            command, cwd=checkout, stdout=subprocess.PIPE, stderr=errors, env=env
        ) as run:
            assert run.stdout is not None
            yield from read(run.stdout)
        if run.returncode != 0:
            errors.seek(0)
            raise OSError(" ".join(lossy(errors.read()).split()))


def log(
    checkout: str | Path,
    revisions: Sequence[str],
    read: Callable[[IO[bytes]], Iterator[bytes]],
    *options: str,
    walk: str = "log",
) -> Iterator[bytes]:
    """The output of git log, or of the command walk, which takes the same options."""
    args = ["-c", "core.quotePath=false", "-c", "advice.graftFileDeprecated=false"]
    args += [walk, "--no-color", "--no-show-signature"]
    args += ["--encoding=UTF-8", "--root", "-M", "--no-relative", "--ignore-submodules=none"]
    return output(checkout, [*args, *options, *revisions, "--"], read)


def unquoted(path: bytes) -> bytes:
    """The path of a patch's header, which git quotes where it has a quote or a control."""
    return codecs.escape_decode(path[1:-1])[0] if path.startswith(b'"') else path


def binary(hunks: Hunks) -> bool:
    """Whether a line that is added against every parent holds a NUL."""
    return any(
        b"\0" in text and all(2 * number in changes for changes in hunks.changes)
        for number, text in hunks.lines.items()
    )


def changed_files(
    lines: Iterable[bytes], merged: Mapping[str, set[bytes]]
) -> Iterator[tuple[str, str, Hunks]]:
    """(commit, path, hunks) of each file of a commit in
    `log -p --diff-merges=separate --unified=<n> --format=%x00%H %P`,
    or with --diff-merges=off where merged is empty.
    A merge yields a file once, from its diffs with all parents, and only a path of merged.
    A binary file is left out."""
    commit, path = "", b""
    parents, number, inside, wanted = 1, 0, False, True
    shown: dict[int, bytes] = {}
    changes: set[int] = set()
    # The paths of a merge.
    files: dict[bytes, Hunks] = {}

    def whole(name: bytes, hunks: Hunks) -> Iterator[tuple[str, str, Hunks]]:
        if hunks.lines and not binary(hunks):
            yield commit, lossy(name), hunks

    for line in itertools.chain(lines, [b"\0"]):
        if line.startswith((b"\0", b"diff ")):
            if changes and parents == 1:
                yield from whole(path, Hunks(shown, [changes]))
            elif changes:
                held = files.setdefault(path, Hunks({}, []))
                held.lines.update(shown)
                held.changes.append(changes)
            shown, changes, inside = {}, set(), False
            if line.startswith(b"\0"):
                made, *above = line[1:].decode().split() or [""]
                if made[:12] != commit:
                    for name, held in files.items():
                        # A parent without a diff has the file as the merge does.
                        if len(held.changes) == parents:
                            yield from whole(name, held)
                    commit, parents, files = made[:12], max(len(above), 1), {}
        elif line.startswith(b"@@"):
            number = int(re.findall(rb"\+(\d+)", line)[0])
            inside = True
        elif not inside:
            if line.startswith(b"+++ "):
                path = line[4:].rstrip(b"\t")
                wanted = parents == 1 or unquoted(path)[2:] in merged.get(commit, ())
                path = path.replace(b"b/", b"", 1)
        # A line that starts with \ says that the line above has no newline.
        elif wanted and not line.startswith(b"\\"):
            if line.startswith(b"-"):
                changes.add(2 * number - 1)
                continue
            shown[number] = line[1:]
            if line.startswith(b"+"):
                changes.add(2 * number)
                # A merge's file is binary only where the NUL is in a line of its own.
                if parents == 1 and b"\0" in line:
                    shown, changes, wanted = {}, set(), False
            number += 1


def first_lines(terms: Sequence[Term], hunks: Hunks) -> list[tuple[Term, int]]:
    """(term, number) of the first line at which each term of terms begins, where the change
    puts it there: against every parent, the term touches an added line
    or runs over the place of a removed one.
    The lines that follow each other in the file are read as one text."""
    first: dict[Term, int] = {}
    for _, group in itertools.groupby(
        enumerate(sorted(hunks.lines)), lambda pair: pair[1] - pair[0]
    ):
        run = [number for _, number in group]
        texts = [*map(composed, readings(b"\n".join(hunks.lines[number] for number in run)))]
        for term, text in itertools.product(terms, texts):
            number, counted = run[0], 0
            at = term.pattern.search(text)
            while at:
                number += text.count("\n", counted, at.start())
                counted = at.start()
                last = number + at[0].count("\n")
                places = range(2 * number, 2 * last + 1)
                if all(not changes.isdisjoint(places) for changes in hunks.changes):
                    first[term] = min(number, first.get(term, number))
                    break
                at = term.pattern.search(text, at.start() + 1)
    return sorted(first.items(), key=lambda pair: pair[1])


def scan(
    checkout: str | Path,
    tips: Sequence[str],
    skipped: Iterable[str] = (),
    workspace: Path | None = None,
    named: Iterable[tuple[str, str]] = (),
    remotes: Sequence[str] = ("origin", config.UPSTREAM),
    whole: Sequence[tuple[str, str, str]] = (),
) -> list[str]:
    """One line for each private term in the commits of tips
    that the tracking refs of remotes and the revisions skipped lack.
    skipped and named are read only where the workspace has terms and tips are given.
    whole: (ref, "blob" or "tree", tip) of each tip that is no commit, whose content is read whole;
    skipped may fill it.
    workspace: the root whose list holds the terms; None finds it from checkout.
    named: (place, text) of further text to scan."""
    held = listed(workspace or holding(checkout))
    if not tips or not held:
        return []
    # git log passes over a tip that is no commit.
    revisions = [*tips, "--not", *(f"--remotes={name}" for name in remotes), *skipped]
    out: dict[tuple[str, str], str] = {}

    def keep(term: Term, place: str, same: str) -> None:
        out.setdefault((same, term.text), f"{place} has the private term {term.text!r}")

    def read(place: str, text: str) -> None:
        for term in found(held, text):
            # The first commit or tag of an identity in its role stands for the rest.
            identity = place.endswith(IDENTITY)
            keep(term, place, f"{place.partition(' of ')[0]} {text}" if identity else place)

    for place, text in named:
        read(place, text)
    # A term of n words that touches a change goes on for n-1 lines at most.
    beside = max((len(term.text.split()) for term in held), default=1) - 1
    # The options of each patch that changed_files reads.
    patched = ["-p", "--text", f"--unified={beside}", "--no-textconv", "--submodule=short"]
    patched += ["--dst-prefix=b/"]

    def keep_lines(hunks: Hunks, before: str, after: str) -> None:
        """Keeps the terms that a file's changes put there.
        before and after stand around the number of a line in its place."""
        # One pass over the file drops the terms no line of it can hold, which most are.
        near = found(
            held, decoded(b"\n".join(hunks.lines[number] for number in sorted(hunks.lines)))
        )
        if near:
            # The first line of a file that holds a term stands for the rest.
            for term, at in first_lines(near, hunks):
                keep(term, f"{before}{at}{after}", before + after)

    for ref, kind, tip in whole:
        name = f"{tip}^{{}}"
        if kind == "blob":
            blob = output(checkout, ["cat-file", "blob", name], lines_of)
            hunks = Hunks(dict(enumerate(blob, 1)), [])
            if not binary(hunks):
                keep_lines(hunks, "line ", f" of {ref}")
            continue
        empty = b"".join(output(checkout, ["hash-object", "-t", "tree", os.devnull], chunks))
        trees = [empty.decode().strip(), name]
        paths = log(checkout, trees, chunks, "-r", "-z", "--name-only", walk="diff-tree")
        for path in filter(None, b"".join(paths).split(b"\0")):
            read(f"the file name {lossy(path)!r} in {ref}", decoded(path))
        patch = log(checkout, trees, lines_of, "-r", *patched, walk="diff-tree")
        for _, file, hunks in changed_files(patch, {}):
            keep_lines(hunks, f"{file}:", f" in {ref}")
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
    # Read whole ahead of the patch, which takes the paths of each merge from them.
    merged: dict[str, set[bytes]] = {}
    texts = itertools.chain(messages_and_paths(b"".join(names), merged), raw_texts(b"".join(raw)))
    for place, text in texts:
        read(place, text)
    patch = log(
        checkout,
        revisions,
        lines_of,
        *patched,
        f"--diff-merges={'separate' if merged else 'off'}",
        "--format=%x00%H %P",
    )
    for commit, path, hunks in changed_files(patch, merged):
        keep_lines(hunks, f"{path}:", f" in {commit}")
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
    whole: Sequence[tuple[str, str, str]] = (),
) -> list[str]:
    """scan's lines and after them one line, fix and then; [] where scan finds nothing.
    A list or commits that fail to read give one line, ending in then."""
    try:
        found = scan(checkout, tips, skipped, workspace, named, remotes, whole)
    except (OSError, layout.LayoutError) as error:
        found, fix = [], f"cannot scan for private terms: {error}; fix that"
    else:
        if not found:
            return []
    return [*found, ", ".join(filter(None, [fix, then]))]
