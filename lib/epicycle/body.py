"""A PR's or issue's Markdown body: sections, marked parts, Needs attention boxes, Decisions."""

from __future__ import annotations

import itertools
import re
import textwrap

from . import fields

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

HEADING = re.compile(r"#{1,2}\s")
COMMENT = re.compile(r"<!--.*-->\s*")
FENCE = re.compile(r"\s{0,3}(`{3,}|~{3,})")
NEEDS_ATTENTION = "Needs attention"
# A Needs attention item: indent and marker, check, box end, text.
NEED = re.compile(r"(\s*[-*+]\s+\[)([ xX])(\]\s+)(\S.*)")
EMPTY_NEEDS = "Nothing: agents are working."
EMPTY_READY = "Nothing: ready to merge."
# {} takes the number of the PR whose branch the PR merges into.
AFTER = "Nothing: ready to merge after #{}."
EMPTY_APPROVE = "Nothing: ready to approve and merge."
APPROVE_AFTER = "Nothing: ready to approve and merge after #{}."
EMPTY_AFTER = re.compile(
    "|".join(r"\d+".join(map(re.escape, line.split("{}"))) for line in (AFTER, APPROVE_AFTER))
)
# The empty-section line of a list with no entry yet.
EMPTY_LIST = "Nothing yet."
# The empty-section line of a list emptied again.
EMPTY_AGAIN = "Nothing open."
PR_SECTIONS = (NEEDS_ATTENTION, "Delivers", "Verification", "Decisions", "Review")
EMPTY = re.compile(
    "|".join(
        [
            *map(re.escape, (EMPTY_NEEDS, EMPTY_READY, EMPTY_APPROVE, EMPTY_LIST, EMPTY_AGAIN)),
            EMPTY_AFTER.pattern,
        ]
    )
)


def ready_line(after: int | None = None, approve: bool = False) -> str:
    """after: the number of the open PR whose branch the PR merges into.
    approve: the user approves the PR before the merge."""
    if after is None:
        return EMPTY_APPROVE if approve else EMPTY_READY
    return (APPROVE_AFTER if approve else AFTER).format(after)


def lines_of(body: str) -> tuple[list[str], str]:
    """(lines, newline) of body; newline is \\r\\n where body holds one."""
    newline = "\r\n" if "\r\n" in body else "\n"
    return body.replace("\r\n", "\n").split("\n"), newline


def starts(text: str, passage: str) -> list[int]:
    """Each index of text where passage stands, overlapping ones included."""
    return [found.start() for found in re.finditer(f"(?={re.escape(passage)})", text)]


def replaced(body: str, old: str, new: str) -> str:
    """body with its one passage old replaced by new, in body's line endings; old and new hold \\n.
    Where new contains old, an old inside a copy of new does not count,
    and a body holding new and no other old returns unchanged.
    An empty new drops old.
    Dropping whole lines also drops their line break and spare blank lines.
    Raises ValueError for any other count of old than one."""
    lines, newline = lines_of(body)
    text = "\n".join(lines)
    copies = starts(text, new) if old in new else []
    found = [
        at
        for at in starts(text, old)
        if not any(copy <= at and at + len(old) <= copy + len(new) for copy in copies)
    ]
    if not found and copies:
        return body
    if not found:
        raise ValueError(
            "the body lacks the --old passage; read the body again and make --old from it"
        )
    if len(found) > 1:
        raise ValueError(
            f"the body holds the --old passage {len(found)} times; "
            "give more of the text around it in --old and --new"
        )
    head, tail = text[: found[0]], text[found[0] + len(old) :]
    whole = (not head or head.endswith("\n")) and (
        not tail or tail.startswith("\n") or old.endswith("\n")
    )
    if new or not whole:
        out = head + new + tail
    else:
        above, below = head.rstrip("\n"), tail.lstrip("\n")
        if above and below:
            out = above + "\n" * max(len(head) - len(above), len(tail) - len(below)) + below
        else:
            out = below or above + ("\n" if above and text.endswith("\n") else "")
    return out.replace("\n", newline)


def normalised(body: str) -> str:
    """body with \\n line endings and no trailing whitespace,
    so bodies compare equal after the host's round trip."""
    return "\n".join(
        line.rstrip() for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ).rstrip()


def unfenced(lines: list[str]) -> list[int]:
    out, fence = [], None
    for index, line in enumerate(lines):
        opened = FENCE.match(line)
        if fence:
            if (
                opened
                and opened.group(1)[0] == fence[0]
                and len(opened.group(1)) >= len(fence)
                and not line.strip().strip(fence[0])
            ):
                fence = None
        elif opened:
            fence = opened.group(1)
        else:
            out.append(index)
    return out


def preamble(lines: list[str]) -> list[int]:
    """The indexes of the lines outside a fence ahead of the first # or ## heading."""
    return list(itertools.takewhile(lambda index: not HEADING.match(lines[index]), unfenced(lines)))


def sections(lines: list[str]) -> list[int]:
    """The index each section opens at: the text before the first heading, if any,
    then each # or ## heading outside a fence."""
    starts = [index for index in unfenced(lines) if HEADING.match(lines[index])]
    if any(line.strip() for line in lines[: starts[0] if starts else len(lines)]):
        starts.insert(0, 0)
    return starts


def section(lines: list[str], name: str) -> tuple[int, int] | None:
    """(heading index of the section titled name, index where the next section opens);
    None for no such section."""
    starts = [index for index in unfenced(lines) if HEADING.match(lines[index])]
    for at, start in enumerate(starts):
        if lines[start].lstrip("#").strip() == name:
            return start, starts[at + 1] if at + 1 < len(starts) else len(lines)
    return None


def marker_lines(lines: list[str], marker: str) -> list[int]:
    """The marker line indexes; refuses a count other than 0 or 2."""
    found = [index for index in unfenced(lines) if lines[index].strip() == marker]
    if len(found) not in (0, 2):
        raise ValueError(
            f"the body holds {len(found)} {marker} lines; keep one above the part and one below"
        )
    return found


def marked(body: str, marker: str) -> str | None:
    lines, _ = lines_of(body)
    found = marker_lines(lines, marker)
    return "\n".join(lines[found[0] + 1 : found[1]]) if found else None


def put_marked(body: str, marker: str, text: str) -> str:
    """The body with text between its marker lines.
    A body without them gains the marked text after its first section."""
    lines, newline = lines_of(body)
    found = marker_lines(lines, marker)
    part = [marker, *text.split("\n"), marker]
    if found:
        out = lines[: found[0]] + part + lines[found[1] + 1 :]
    else:
        starts = sections(lines)
        cut = starts[1] if len(starts) > 1 else len(lines)
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        out = head + ([""] if head else []) + part + ([""] if tail else []) + tail
    return newline.join(out)


def with_section(text: str, name: str, held: Sequence[str]) -> str:
    """text with the ## section name of PR_SECTIONS holding the lines held.
    The section replaces its text, else goes before the first section PR_SECTIONS orders after it,
    else at the end.
    Empty held drops the section."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    if ending:
        lines.pop()
    span = section(lines, name)
    if span is None:
        later = PR_SECTIONS[PR_SECTIONS.index(name) + 1 :]
        cut = next(
            (
                index
                for index in unfenced(lines)
                if HEADING.match(lines[index]) and lines[index].lstrip("#").strip() in later
            ),
            len(lines),
        )
        span = cut, cut
    head, tail = trimmed(lines[: span[0]]), trimmed(lines[span[1] :])
    part = [f"## {name}", "", *held] if held else []
    out = head
    for block in (part, tail):
        if block:
            out = out + ([""] if out else []) + block
    return newline.join(out) + ending


def trimmed(lines: list[str]) -> list[str]:
    start = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    end = next((i for i in range(len(lines), start, -1) if lines[i - 1].strip()), start)
    return lines[start:end]


def needs(lines: list[str]) -> list[tuple[int, bool, str]] | None:
    """(index, checked, text) of each item of the Needs attention section of lines;
    None for no section."""
    span = section(lines, NEEDS_ATTENTION)
    if span is None:
        return None
    found = (
        (index, NEED.fullmatch(lines[index].rstrip()))
        for index in unfenced(lines)
        if span[0] < index < span[1]
    )
    return [(index, match.group(2) != " ", match.group(4)) for index, match in found if match]


def boxes(text: str) -> tuple[set[str], set[str]]:
    """(unchecked texts, checked texts) of Needs attention."""
    out = (set(), set())
    for _, checked, held in needs(lines_of(text)[0]) or ():
        out[checked].add(held)
    return out


def pending(text: str) -> bool | None:
    """Whether an item is unchecked; None for no list."""
    found = needs(lines_of(text)[0])
    return any(not checked for _, checked, _ in found) if found else None


MARKER = re.compile(r"[-*+]\s+")
BOLD = re.compile(r"\*\*(.+?)\*\*\s*")


def name_of(text: str) -> str | None:
    """The name text opens with: the leading bold span without a trailing . or :;
    None for none."""
    match = BOLD.match(text)
    if not match:
        return None
    held = match.group(1).strip()
    return held[:-1].rstrip() if held.endswith((".", ":")) else held


def unmarked(line: str) -> str:
    line = line.strip()
    return MARKER.sub("", line, count=1) if MARKER.match(line) else line


def put_need(text: str, name: str, item: str) -> str:
    """text with item unchecked under Needs attention:
    the first line after `**<name>.** `, each further line an indented sub-bullet.
    Unchanged where an unchecked item of name holds item.
    Raises ValueError, naming the items' names,
    where an item of name holds another text or is checked.
    An empty-section line under a list gives way to item."""
    first, *details = item.split("\n")
    details = [unmarked(detail) for detail in details]
    block = [f"- [ ] **{name}.** {first}", *(f"  - {detail}" for detail in details)]
    lines, newline = lines_of(text)
    found = needs(lines)
    if not found:
        return put_first(text, block)
    starts = {index for index, _, _ in found}

    def below(index: int) -> int:
        after = index + 1
        while (
            after < len(lines)
            and after not in starts
            and lines[after][:1].isspace()
            and lines[after].strip()
        ):
            after += 1
        return after

    names = ", ".join(held for held in (name_of(held) for _, _, held in found) if held)
    for index, checked, held in found:
        if name_of(held) != name:
            continue
        if checked:
            raise ValueError(
                f"the item {name} is checked; the items' names: {names}; pass another name"
            )
        own = [unmarked(line) for line in lines[index + 1 : below(index)]]
        if BOLD.sub("", held, count=1).rstrip() != first or own != details:
            raise ValueError(
                f"the item {name} holds another text; the items' names: {names}; pass another name"
            )
        return text
    after = below(found[-1][0])
    lines[after:after] = block
    free = set(unfenced(lines))
    span = section(lines, NEEDS_ATTENTION)
    assert span is not None
    held = any(
        index in free and EMPTY.fullmatch(lines[index].strip())
        for index in range(span[0] + 1, span[1])
    )
    return put_first(newline.join(lines), []) if held else newline.join(lines)


def put_first(text: str, first: Sequence[str], last: Sequence[str] = ()) -> str:
    """text with the lines first opening Needs attention and the lines last closing it;
    drops its empty-section lines."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    span = section(lines, NEEDS_ATTENTION)
    if span is None:
        heads = [index for index in unfenced(lines) if lines[index].startswith("## ")]
        cut = heads[0] if heads else len(lines)
        # put_marked rewrites a marked part: the section goes above one that opens the body.
        above = next((index for index in reversed(range(cut)) if lines[index].strip()), None)
        if above is not None and COMMENT.fullmatch(lines[above]):
            if lines[:above].count(lines[above]) == 0:
                cut = above
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        return (
            newline.join(
                head
                + ([""] if head else [])
                + [f"## {NEEDS_ATTENTION}", "", *blocks(first, last)]
                + ([""] + tail if tail else [])
            )
            + ending
        )
    start, end = span
    free = set(unfenced(lines))
    rest = trimmed(
        [
            line
            for index, line in enumerate(lines[start + 1 : end], start + 1)
            if index not in free or not EMPTY.fullmatch(line.strip())
        ]
    )
    part = [lines[start], "", *blocks(first, rest, last), *([""] if end < len(lines) else [])]
    return newline.join(lines[:start] + part + lines[end:]) + (ending if end == len(lines) else "")


def blocks(*held: Sequence[str]) -> list[str]:
    out = []
    for block in held:
        if block:
            out += [*([""] if out else []), *block]
    return out


def put_ready(text: str, line: str) -> str:
    return put_first(text, [], [line]) if needs(lines_of(text)[0]) else put_first(text, [line])


def check_need(text: str, name: str) -> tuple[str, bool, int]:
    """(text with the item of name checked, whether it was checked before,
    the count left unchecked).
    Raises ValueError, naming the unchecked names, where no item holds name."""
    lines, newline = lines_of(text)
    found = needs(lines) or []
    unchecked = [held.rstrip() for _, checked, held in found if not checked]
    named = [name for name in map(name_of, unchecked) if name]
    unnamed = [held for held in unchecked if not name_of(held)]
    matches = [(index, checked) for index, checked, held in found if name_of(held) == name]
    if not matches:
        raise ValueError(
            f"no item under {NEEDS_ATTENTION} is named {name}; the unchecked names: "
            f"{', '.join(named) or 'none'}"
            + (
                f"; unchecked without a name: {'; '.join(unnamed)}: "
                "give each a name, - [ ] **<name>.** <text>"
                if unnamed
                else ""
            )
        )
    left = sum(not checked for _, checked, _ in found)
    index, checked = matches[0]
    if checked:
        return text, True, left
    match = NEED.fullmatch(lines[index].rstrip())
    assert match is not None
    lines[index] = f"{match.group(1)}x{match.group(3)}{match.group(4)}"
    return newline.join(lines), False, left - 1


DECISIONS = "Decisions"
TOPIC = re.compile(r"<details>\s*<summary>\s*<b>(.*?)</b>\s*</summary>\s*")
GROUP_END = re.compile(r"</details>\s*")
DECISION = re.compile(r"[-*+]\s+(.*)")
# An ordered list entry, which no Decision opens.
ORDERED = re.compile(r"\d+[.)]\s+.*")
# A new Decisions section goes before the first task heading or this one.
REVIEW_HEADING = re.compile(r"##\s+Review\s*")


def decision_lines(name: str, text: str) -> list[str]:
    """The lines of the Decision name holding text:
    the first line after `- **<name>.** `, later lines indented two spaces,
    a table after a blank line."""
    held = trimmed(text.replace("\r\n", "\n").split("\n"))
    if not held:
        raise ValueError("the Decision's text is empty; pass its text")
    first, *rest = held
    out = [f"- **{name}.** {first.strip()}"]
    later = textwrap.dedent("\n".join(rest)).split("\n") if rest else []
    free = set(unfenced(later))
    for index, line in enumerate(later):
        if (
            index in free
            and line.startswith("|")
            and out[-1].strip()
            and not out[-1].lstrip().startswith("|")
        ):
            out.append("")
        out.append(f"  {line}" if line.strip() else "")
    return out


def decisions(
    lines: list[str], span: tuple[int, int]
) -> tuple[list[list[Any]], list[tuple[str | None, int, int]]]:
    """(groups, Decisions) of the Decisions section at span.
    A group is [topic, index of its opening line, index of its </details> line].
    A Decision is (name or None, index of its bullet, index past its last nonblank line).
    Raises ValueError, naming the line, for an ordered list entry
    and for unindented text right after a Decision."""
    free = set(unfenced(lines))

    def bound(index: int) -> bool | str:
        line = lines[index]
        return (
            index in free and line.strip() and not line[:1].isspace() and not line.startswith("|")
        )

    groups, found, group = [], [], None
    index = span[0] + 1
    while index < span[1]:
        line = lines[index]
        opened, closed = TOPIC.fullmatch(line), GROUP_END.fullmatch(line)
        bullet = DECISION.fullmatch(line.rstrip()) if index in free else None
        if index in free and ORDERED.fullmatch(line.rstrip()):
            raise ValueError(
                f"the Decisions hold the numbered line {line.strip()!r}; make it a - bullet"
            )
        if index in free and opened:
            group = [opened.group(1).strip(), index, span[1]]
            groups.append(group)
        elif index in free and closed and group:
            group[2], group = index, None
        elif bullet:
            stop = index + 1
            while stop < span[1] and not bound(stop):
                stop += 1
            last = stop
            while not lines[last - 1].strip():
                last -= 1
            found.append((name_of(bullet.group(1)), index, last))
            after = lines[stop] if stop < span[1] else ""
            if (
                lines[stop - 1].strip()
                and after.strip()
                and not DECISION.fullmatch(after.rstrip())
                and not TOPIC.fullmatch(after)
                and not GROUP_END.fullmatch(after)
            ):
                raise ValueError(
                    f"the Decisions hold the line {after.strip()!r} right after a Decision; indent the line two "
                    "spaces under that Decision, or put a blank line ahead of the line"
                )
            index = stop
            continue
        index += 1
    return groups, found


def put_decision(text: str, name: str, held: str, topic: str | None = None) -> str:
    """text with the Decision name holding held, as decision_lines gives.
    It replaces the Decision of name, else goes last, or last in the topic group topic names
    where the Decisions hold groups.
    Raises ValueError, naming the groups, for a new name when topic names no group."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    if ending:
        lines.pop()
    new = decision_lines(name, held)
    span = section(lines, DECISIONS)
    if span is None and topic is not None:
        raise ValueError("the Decisions hold no topic group; drop --topic")
    if span is None:
        heads = [
            index
            for index in unfenced(lines)
            if fields.heading_task(lines[index]) or REVIEW_HEADING.fullmatch(lines[index])
        ]
        cut = heads[0] if heads else len(lines)
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        return (
            newline.join(
                head
                + ([""] if head else [])
                + [f"## {DECISIONS}", "", *new]
                + ([""] + tail if tail else [])
            )
            + ending
        )
    groups, found = decisions(lines, span)
    at = next(((start, stop) for held_name, start, stop in found if held_name == name), None)
    if at is None:
        topics = ", ".join(topic for topic, _, _ in groups)
        if groups and topic is None:
            raise ValueError(f"the Decisions hold the topic groups {topics}; pass --topic <topic>")
        if topic is not None and not groups:
            raise ValueError("the Decisions hold no topic group; drop --topic")
        if groups:
            assert topic is not None
            group = next((group for group in groups if group[0] == topic.strip()), None)
            if group is None:
                raise ValueError(f"no topic group is named {topic}; the groups: {topics}")
            inside = [stop for _, start, stop in found if group[1] < start < group[2]]
            at = (inside[-1], inside[-1]) if inside else (group[1] + 1, group[1] + 1)
        elif found:
            at = (found[-1][2], found[-1][2])
        else:
            free = set(unfenced(lines))
            rest = trimmed(
                [
                    lines[index]
                    for index in range(span[0] + 1, span[1])
                    if index not in free or not EMPTY.fullmatch(lines[index].strip())
                ]
            )
            part = [
                lines[span[0]],
                "",
                *rest,
                *([""] if rest else []),
                *new,
                *([""] if span[1] < len(lines) else []),
            ]
            return newline.join(lines[: span[0]] + part + lines[span[1] :]) + ending
    start, stop = at
    if start < stop and lines[stop - 1].lstrip().startswith("|") and not parted(new[-1]):
        ahead = next(
            (index for index in range(stop, len(lines)) if lines[index].strip()), len(lines)
        )
        if ahead < len(lines) and DECISION.fullmatch(lines[ahead].rstrip()):
            stop = ahead
    after = lines[stop] if stop < len(lines) else ""
    lines[start:stop] = [
        *([""] if parted(lines[start - 1]) else []),
        *new,
        *([""] if parted(after) or after.strip() and parted(new[-1]) else []),
    ]
    return newline.join(lines) + ending


def parted(line: str) -> bool:
    """Whether a Decision next to line takes a blank line between:
    line is a table row, or text that opens no bullet and is not indented."""
    return (
        line.lstrip().startswith("|")
        or bool(line.strip())
        and not line[:1].isspace()
        and not DECISION.fullmatch(line)
    )


def held_decisions(text: str) -> tuple[dict[str, str], list[str]]:
    """(named, unnamed) of text's Decisions.
    named: name -> text of each named Decision, as put_decision takes it:
    its bullet past the bold name, then its later lines.
    unnamed: the stripped lines of each Decision without a name and each other line of the section.
    Raises ValueError as decisions does."""
    lines = lines_of(text)[0]
    span = section(lines, DECISIONS)
    if span is None:
        return {}, []
    found = decisions(lines, span)[1]
    named_text, unnamed, covered = {}, [], set()
    for name, start, stop in found:
        covered.update(range(start, stop))
        if name is None:
            unnamed.append("\n".join(line.strip() for line in lines[start:stop]))
        elif name not in named_text:
            bullet = DECISION.fullmatch(lines[start].rstrip())
            assert bullet is not None
            first = bullet.group(1)
            bold = BOLD.match(first)
            assert bold is not None
            named_text[name] = "\n".join([first[bold.end() :], *lines[start + 1 : stop]])
    unnamed += [
        lines[index].strip()
        for index in range(span[0] + 1, span[1])
        if index not in covered
        and lines[index].strip()
        and not EMPTY.fullmatch(lines[index].strip())
        and not TOPIC.fullmatch(lines[index])
        and not GROUP_END.fullmatch(lines[index])
    ]
    return named_text, unnamed
