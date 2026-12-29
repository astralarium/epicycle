"""The form of each line `epc` reads back from a host body."""

from __future__ import annotations

import html
import re

from .layout import NAME
from .layout import OWNER_REPO

# A task line's rank, which its status gives.
PLANNED, STARTED, DONE, CANCELLED = range(4)
PLANNED_STATUS = "Planned"
BLOCKED = "Blocked by "
CANCELLED_WORD = "Cancelled"
COMMIT = "[0-9a-f]{12}"
STARTED_STATUS = "In progress"
OPENINGS = f"{STARTED_STATUS}|Review [0-9]+|{BLOCKED}"

NAME_FORM = "#<n>.<k>"
OWNED_FORM = f"<owner>/<repo>{NAME_FORM}"
# A Waits for entry: a task, or with k None the whole issue <n>, a feature or an epic.
# own is None for the entry's repo.
WAIT = re.compile(rf"(?P<own>{OWNER_REPO})?#(?P<number>[1-9][0-9]*)(?P<k>\.[1-9][0-9]*)?")
# The start of a line of an issue that waits for a merge.
AFTER_MERGE = re.compile(rf"After (?:{OWNER_REPO})?#[1-9][0-9]* merges:")

# A task line holds its name as code: the name, rest.
BOXED = re.compile(rf"- \[[ xX]\] `({NAME})`(.*)")
# A list item that opens with a task's name outside code: box, strike, name, rest.
UNCODED = re.compile(rf"- (\[[ xX]\] )?(~~)?({NAME})(.*)")
# A struck task line: task name, title, status.
STRUCK = re.compile(rf"- ~~`({NAME})`\s*(.*?)~~:\s*(.*)")
# A title may hold `: `, and so may a note after a started status, which is read first.
EXACT = re.compile(rf"(.*): +({PLANNED_STATUS}|{COMMIT})")
NOTED = re.compile(rf"(.*): +((?:{OPENINGS}).*)")
HEADING = re.compile(rf"##\s+`({NAME})`(?:\s.*)?")
DECISIONS = "Decisions"
# The opening line of a collapsed section, Decisions or a task's: its name, then the task.
COLLAPSED = re.compile(
    rf"<details><summary><b>({DECISIONS}|<code>({NAME})</code>(?:\s.*)?)</b></summary>\s*"
)
# A task line and a section's opening as posted from a feature file,
# the issue's number still standing as N.
UNFILLED_LINE = re.compile(r"(- \[[ xX]\] `#)N(?=\.[0-9]+`)")
UNFILLED_OPENING = re.compile(r"(<details><summary><b><code>#)N(?=\.[0-9]+</code>)")
BACKTICKED = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")
CODE = re.compile(r"<code>(.*?)</code>")
CODE_SPAN = re.compile(r"(<code>.*?</code>)")


def review_status(number: int) -> str:
    return f"Review {number}"


def blocked_status(item: str) -> str:
    return BLOCKED + item


def cancelled_status(reason: str) -> str:
    return f"{CANCELLED_WORD}: {reason}"


class TaskLine:
    """name: the task's name as the line holds it, #<n>.<k>."""

    def __init__(self, name: str, title: str, status: str) -> None:
        self.name, self.title, self.status = name, title, status

    @property
    def rank(self) -> int:
        if re.fullmatch(COMMIT, self.status):
            return DONE
        if re.match(OPENINGS, self.status):
            return STARTED
        return CANCELLED if self.status.startswith(CANCELLED_WORD) else PLANNED

    @property
    def blocked(self) -> bool:
        return self.status.startswith(BLOCKED)

    @property
    def blocker(self) -> str:
        """The item that blocks the task, as the line names it; empty for a task not blocked."""
        if not self.blocked:
            return ""
        # A note may follow the item.
        return self.status.removeprefix(BLOCKED).partition(" ")[0].rstrip(",:;.")

    def text(self) -> str:
        named = section_name(self.name, self.title) if self.title else f"`{self.name}`"
        if self.rank == CANCELLED:
            return f"- ~~{named}~~: {self.status}"
        return f"- [{'x' if self.rank == DONE else ' '}] {named}: {self.status}"


def section_name(name: str, title: str) -> str:
    """The name of a task's section, as collapsed takes it."""
    return f"`{name}` {title}"


def title_status(rest: str) -> tuple[str, str]:
    """rest: a task line past its task name."""
    if rest.startswith(":"):
        return "", rest[1:].strip()
    held = rest.strip()
    found = NOTED.fullmatch(held) or EXACT.fullmatch(held)
    if found:
        return found[1], found[2]
    title, colon, status = held.rpartition(": ")
    return (title, status.strip()) if colon else (held, "")


def task_line(line: str) -> TaskLine | None:
    """Reads a line without its trailing space.
    The box is not read: a boxed line that is neither started nor finished is Planned.
    A struck line's status opens with Cancelled, whatever the line holds."""
    struck = STRUCK.fullmatch(line)
    if struck:
        name, title, status = (part.strip() for part in struck.groups())
        if not status.startswith(CANCELLED_WORD):
            status = cancelled_status(status) if status else CANCELLED_WORD
        return TaskLine(name, title, status)
    boxed = BOXED.fullmatch(line)
    if not boxed:
        return None
    found = TaskLine(boxed[1], *title_status(boxed[2]))
    if found.rank not in (STARTED, DONE):
        found.status = PLANNED_STATUS
    return found


def coded_line(line: str) -> str:
    """line, which UNCODED matches, as task_line reads it: a box it has stays."""
    found = UNCODED.match(line)
    assert found, line
    box, struck, name, rest = found.groups()
    if not struck:
        return f"- {box or '[ ] '}`{name}`{rest}"
    title, _, status = rest.partition("~~")
    status = status.lstrip(": ")
    if not status.startswith(CANCELLED_WORD):
        status = cancelled_status(status) if status else CANCELLED_WORD
    return TaskLine(name, title.strip(), status).text()


def holds_status(title: str) -> bool:
    """Whether a Planned line of the title reads back with another title or status."""
    found = task_line(TaskLine("#1.1", title, PLANNED_STATUS).text())
    return found is None or (found.title, found.status) != (title, PLANNED_STATUS)


def collapsed(name: str, held: list[str]) -> list[str]:
    """The lines of the collapsed section name holding held, closed.
    The summary line is HTML: the host reads no Markdown there."""
    shown = BACKTICKED.sub(r"<code>\2</code>", html.escape(name, quote=False))
    opening = f"<details><summary><b>{shown}</b></summary>"
    return [opening, "", *held, *([""] if held else []), "</details>"]


def collapsed_name(line: str) -> str | None:
    """The name, as collapsed took it, of the section line opens; None for no such opening."""
    found = COLLAPSED.fullmatch(line)
    return html.unescape(CODE.sub(r"`\1`", found[1])) if found else None


def heading_task(line: str) -> str | None:
    """Returns the name of the task a section's opening names."""
    found = HEADING.fullmatch(line)
    if found:
        return found[1]
    held = COLLAPSED.fullmatch(line)
    return held[2] if held else None


# The line a Waits for starts on: its label, in any case, opens the line,
# after an indent, a list marker or a checkbox at most.
# The label ends in a colon or is bold, which sets it apart from a sentence.
WAITS = re.compile(
    r"\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\[[ xX]\]\s+)?"
    r"(?:[*_]*Waits for[*_]*\s*:|(\*\*|__)Waits for\1)[*_]*(.*)",
    re.IGNORECASE,
)


def indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def waits_lines(lines: list[str]) -> list[tuple[int, list[str]]]:
    """Returns (line index, entries) of each Waits for in a section's lines, unchecked,
    an empty entry too.
    The caller blanks fenced lines."""
    out: list[tuple[int, list[str]]] = []
    for index, line in enumerate(lines):
        found = WAITS.fullmatch(line)
        if not found:
            continue
        value = [found[2]]
        for further in lines[index + 1 :]:
            if not (further.strip() and indent(further) > indent(line)):
                break
            value.append(further.strip())
        out.append((index, [entry.strip() for entry in " ".join(value).split(",")]))
    return out


def waits_for(lines: list[str]) -> list[str]:
    """Returns the entries of waits_lines."""
    return [entry for _, entries in waits_lines(lines) for entry in entries]


# A feature file's task of an earlier file: its branch in backticks, then the task's number.
SIBLING = re.compile(r"`([^`\s]+)`\s+task\s+([0-9]+)\b(?!\.[0-9])")


# Header lines, read ahead of a body's first heading (body.preamble).
OWNER = re.compile(r"-\s+Owner:\s*`([^`\s]+)`\s*")
# A value outside its form is read whole, so its reader names it as no branch.
BASE = re.compile(r"-\s+Base:\s*(.*?)\s*")
# The form of a Base value a feature file holds.
BRANCH_OR_ITEM = re.compile(r"(?:[\w.-]+/[\w.-]+)?#[0-9]+|[\w./+@-]*\w")
EPIC = re.compile(r"-\s+Epic:\s*(\S+)\s*")
# A PR body's first line.
CLOSES = re.compile(r"- Closes (#[0-9]+)\s*")


def value_of(pattern: re.Pattern[str], line: str) -> str | None:
    found = pattern.fullmatch(line)
    return found[1] if found else None


def owner_line(owner: str) -> str:
    return f"- Owner: `{owner}`"


def owner_in(line: str) -> str | None:
    return value_of(OWNER, line)


def base_line(named: str | int) -> str:
    """named: a feature issue's number, else a branch."""
    return f"- Base: #{named}" if isinstance(named, int) else f"- Base: `{named}`"


def base_in(line: str) -> str | None:
    """Returns the branch or item as written, without the backticks around the value."""
    value = value_of(BASE, line)
    return None if value is None else re.sub(r"^`([^`]*)`$", r"\1", value)


def closes_line(number: int) -> str:
    return f"- Closes #{number}"


def closes_in(line: str) -> str | None:
    return value_of(CLOSES, line)


def epic_line(item: str) -> str:
    return f"- Epic: {item}"
