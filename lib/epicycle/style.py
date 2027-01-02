"""Marks and color what epc shows a person at a terminal; a pipe or an agent reads plain text."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Optional
from typing import TextIO

from . import environment

# Each kind of line, named by the word a plain `epc doctor` line holds.
FAILED, NEEDS, NOTE, OK = "failed", "needs user", "note", "ok"
# The kind of a recommendation, of which doctor prints only the number.
ADVICE = "recommendation"
# kind -> (mark, the mark where the terminal's encoding lacks it, color); a note has none.
MARKS = {FAILED: ("✗", "x", "31"), NEEDS: ("!", "!", "33"), OK: ("✓", "+", "32")}
BOLD = "1"
# A terminal's escape sequences and control characters, newline and tab aside.
ESCAPES = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)|[^\[\]\n])?|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
COMMAND = re.compile(r"`([^`\n]+)`")
# The step that follows from the running command alone (next_step); empty for none.
NEXT: list[str] = []


@dataclass(frozen=True)
class Finding:
    """What a line of `epc doctor` says."""

    kind: str
    text: str
    repo: Optional[str] = None  # the name in the workspace of the repo it is about
    command: Optional[str] = None  # the command that fixes it
    limit: bool = False  # whether it is about a limit on the agents' login
    admin: bool = True  # false where it takes an admin of the repo, and the user is not one
    stops: bool = False  # whether the folder is not set up, and `epc setup` ends at its step


def ask(step: str, to_user: bool = False) -> str:
    """step, which only the user takes, as its reader gets it: an agent is told to ask.
    to_user: the user reads it, also in an agent's session."""
    return step if to_user or not environment.agent_session() else f"ask the user to {step}"


def escaped(text: str) -> str:
    """text on one line, its newlines and control characters as backslash escapes."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def styled(stream: Optional[TextIO]) -> bool:
    """Whether a person reads stream at a terminal."""
    return stream is not None and not environment.agent_session() and stream.isatty()


def color(text: str, code: str) -> str:
    if environment.NO_COLOR.read() or environment.TERM.read() == "dumb":
        return text
    return f"\033[{code}m{text}\033[0m"


def symbol(mark: str, plain: str, stream: TextIO) -> str:
    try:
        mark.encode(stream.encoding or "ascii")
    except UnicodeEncodeError:
        return plain
    return mark


def render(text: str, stream: TextIO) -> str:
    """text for a terminal: its escape codes removed, each `command` bold,
    a character the encoding lacks as a backslash escape."""
    encoding = stream.encoding or "ascii"
    text = ESCAPES.sub("", text).encode(encoding, "backslashreplace").decode(encoding)
    return COMMAND.sub(lambda found: f"`{color(found[1], BOLD)}`", text)


def line(text: str, kind: Optional[str], stream: TextIO) -> str:
    """render(text), with the mark of kind, where it has one, after its indentation."""
    if kind not in MARKS:
        return render(text, stream)
    body = text.lstrip(" ")
    mark, plain, code = MARKS[kind]
    indent = text[: len(text) - len(body)]
    return f"{indent}{color(symbol(mark, plain, stream), code)} {render(body, stream)}"


def emit(text: str, kind: Optional[str], stream: Optional[TextIO]) -> None:
    """Prints text unchanged, and at a terminal as one finding of kind:
    its first line marked, the others indented under it, empty ones left out."""
    if styled(stream):
        assert stream
        if kind is None:
            text = render(text, stream)
        else:
            first, *rest = [part for part in text.split("\n") if part.strip()] or [""]
            indent = " " * (len(first) - len(first.lstrip(" ")) + 2)
            text = "\n".join(
                [line(first, kind, stream), *(f"{indent}{render(part, stream)}" for part in rest)]
            )
    print(text, file=stream, flush=True)


def say(text: str, kind: Optional[str] = None) -> None:
    emit(text, kind, sys.stdout)


def next_step(text: str) -> None:
    """Keeps text for the command's last line, which cli.main prints where the command exits 0."""
    NEXT[:] = [text]


def say_rerun(text: str) -> None:
    """Prints text, which names the command to run next, and drops the step next_step kept."""
    NEXT.clear()
    print(text, flush=True)


def doctor(kind: str, text: str) -> None:
    """A finding of epc doctor, a failure on stderr.
    Plain, each of its lines names the kind and holds no escape code."""
    stream = sys.stderr if kind == FAILED else sys.stdout
    if styled(stream):
        emit(text, kind, stream)
        return
    for part in text.split("\n"):
        if part.strip():
            print(f"epc doctor: {kind}: {ESCAPES.sub('', part)}", file=stream)


def error(command: str, message: str) -> None:
    """The error lines of command, such as `epc sync`, on stderr."""
    if command == "epc doctor" and not styled(sys.stderr):
        doctor(FAILED, message)
        return
    for part in filter(None, message.splitlines()):
        emit(f"{command}: {part}", FAILED, sys.stderr)
