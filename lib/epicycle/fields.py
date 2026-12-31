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

NAME_FORM = "#<n>.<k>"
OWNED_FORM = f"<owner>/<repo>{NAME_FORM}"
# A Waits for entry: a task, or with k None the whole issue <n>, a feature or an epic.
# own is None for the entry's repo.
WAIT = re.compile(rf"(?P<own>{OWNER_REPO})?#(?P<number>[1-9][0-9]*)(?P<k>\.[1-9][0-9]*)?")
# The start of a line of an issue that waits for a merge.
AFTER_MERGE = re.compile(rf"After (?:{OWNER_REPO})?#[1-9][0-9]* merges:")

# The statuses of a task line that is not cancelled; an item is <owner>/<repo>#<n>, or #<n>.
ITEM = rf"(?:{OWNER_REPO})?#[1-9][0-9]*"
STATUS = rf"{PLANNED_STATUS}|{STARTED_STATUS}|{BLOCKED}{ITEM}|{COMMIT}"
# A task line: task name, title, status.
BOXED = re.compile(rf"- \[[ xX]\] `({NAME})`(?: (.*))?: ({STATUS})")
# A struck task line: task name, title, status.
STRUCK = re.compile(rf"- ~~`({NAME})`(?: (.*?))?~~: ({CANCELLED_WORD}: \S.*)")
# A list item that opens as a task line does: a box or a strike, then a name, the group.
OPENS_AS_TASK = re.compile(rf"\s*(?:[-*+]|\d+[.)])\s*(?:\[[ xX]?\]\s*(?:~~)?|~~)`?({NAME})")
# A line that opens with a task's name, in code or not: a heading, a list item or the name itself.
OPENS_WITH_TASK = re.compile(
    rf"\s*(?:#+\s+|(?:[-*+]|\d+[.)])\s*(?:\[[ xX]?\]\s*)?(?:~~)?)?`?({NAME})"
)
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
        if self.status == STARTED_STATUS or self.blocked:
            return STARTED
        return CANCELLED if self.status.startswith(CANCELLED_WORD) else PLANNED

    @property
    def blocked(self) -> bool:
        return self.status.startswith(BLOCKED)

    @property
    def blocker(self) -> str:
        """The item that blocks the task, as the line names it; empty for a task not blocked."""
        return self.status.removeprefix(BLOCKED) if self.blocked else ""

    def text(self) -> str:
        named = section_name(self.name, self.title) if self.title else f"`{self.name}`"
        if self.rank == CANCELLED:
            return f"- ~~{named}~~: {self.status}"
        return f"- [{'x' if self.rank == DONE else ' '}] {named}: {self.status}"


def section_name(name: str, title: str) -> str:
    """The name of a task's section, as collapsed takes it."""
    return f"`{name}` {title}"


def task_line(line: str) -> TaskLine | None:
    """Reads a line without its trailing space; None for any form but those of TaskLine.text.
    The box is free, except that a commit needs it checked."""
    found = STRUCK.fullmatch(line) or BOXED.fullmatch(line)
    if not found:
        return None
    name, title, status = found.groups()
    if line.startswith("- [ ]") and re.fullmatch(COMMIT, status):
        return None
    return TaskLine(name, (title or "").strip(), status)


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


def opening_task(line: str) -> str | None:
    """Returns the name of the task a line opens with."""
    found = OPENS_WITH_TASK.match(line)
    return found[1] if found else heading_task(line)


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
