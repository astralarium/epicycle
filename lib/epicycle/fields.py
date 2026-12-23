"""The form of each line `epc` reads back from a host body."""

from __future__ import annotations

import re

# A task line's rank, which its status gives.
PLANNED, STARTED, DONE, CANCELLED = range(4)
PLANNED_STATUS = "Planned"
BLOCKED = "Blocked by "
CANCELLED_WORD = "Cancelled"
COMMIT = "[0-9a-f]{12}"
OPENINGS = f"In progress|Review [0-9]+|{BLOCKED}"

# A task line: task name up to a space or colon, rest.
BOXED = re.compile(r"- \[[ xX]\] ([^\s:]+)(.*)")
# A struck task line: task name, title, status.
STRUCK = re.compile(r"- ~~([^\s:~]+)\s*(.*?)~~:\s*(.*)")
# A title may hold `: `, and so may a note after a started status, which is read first.
EXACT = re.compile(rf"(.*): +({PLANNED_STATUS}|{COMMIT})")
NOTED = re.compile(rf"(.*): +((?:{OPENINGS}).*)")
HEADING = re.compile(r"##\s+([^\s:]+#\d+\.\d+)(?:\s.*)?")


def started_status(task_branch: str) -> str:
    return f"In progress (`{task_branch}`)"


def review_status(number: int, task_branch: str) -> str:
    return f"Review {number} (`{task_branch}`)"


def blocked_status(item: str) -> str:
    return BLOCKED + item


def cancelled_status(reason: str) -> str:
    return f"{CANCELLED_WORD}: {reason}"


class TaskLine:
    def __init__(self, task: str, title: str, status: str) -> None:
        self.task, self.title, self.status = task, title, status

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

    def text(self) -> str:
        named = f"{self.task} {self.title}" if self.title else self.task
        if self.rank == CANCELLED:
            return f"- ~~{named}~~: {self.status}"
        return f"- [{'x' if self.rank == DONE else ' '}] {named}: {self.status}"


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
        task, title, status = (part.strip() for part in struck.groups())
        if not status.startswith(CANCELLED_WORD):
            status = cancelled_status(status) if status else CANCELLED_WORD
        return TaskLine(task, title, status)
    boxed = BOXED.fullmatch(line)
    if not boxed:
        return None
    found = TaskLine(boxed[1], *title_status(boxed[2]))
    if found.rank not in (STARTED, DONE):
        found.status = PLANNED_STATUS
    return found


def heading(task: str, title: str) -> str:
    return f"## {task} {title}"


def heading_task(line: str) -> str | None:
    """Returns the task a section's heading names."""
    found = HEADING.fullmatch(line)
    return found[1] if found else None


# A Waits for: a list item at the left margin, in any case, marker or bold.
WAITS = re.compile(r"(?:[-*+]|\d+[.)])\s+[*_]*Waits for[*_]*\s*:[*_]*(.*)", re.IGNORECASE)


def waits_for(lines: list[str]) -> list[str]:
    """Returns each entry of every Waits for in a section's lines, unchecked, an empty one too.
    The caller blanks fenced lines."""
    entries: list[str] = []
    for index, line in enumerate(lines):
        found = WAITS.fullmatch(line)
        if not found:
            continue
        value = [found[1]]
        for further in lines[index + 1 :]:
            if not (further[:1].isspace() and further.strip()):
                break
            value.append(further.strip())
        entries += [entry.strip() for entry in " ".join(value).split(",")]
    return entries
