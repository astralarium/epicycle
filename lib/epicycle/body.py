"""A PR's or issue's Markdown body: its sections, the part between two marker lines, the
checkbox list of its Needs attention section and its Decisions.

Usage: put_marked(body, marker, text) rewrites the marked part; marked(body, marker) reads it;
section(lines, name) finds a section by its heading; with_section(body, name, lines) writes a PR
body's section; pending(body), boxes(body), put_need(body, name, text), put_first(body, lines),
ready_line(after, approve), put_ready(body, line) and check_need(body, name) read and edit
Needs attention; put_decision(body, name, text, topic) writes a Decision; held_decisions(body)
reads them; normalised(body) compares two bodies.

Environment: none.
"""

import re
import textwrap

# A section's heading: # or ##.
HEADING = re.compile(r"#{1,2}\s")
FENCE = re.compile(r"\s{0,3}(`{3,}|~{3,})")
NEEDS_ATTENTION = "Needs attention"
# A Needs attention item: its indent, marker and box, its check, the box's end, its text.
NEED = re.compile(r"(\s*[-*+]\s+\[)([ xX])(\]\s+)(\S.*)")
# Needs attention's empty-section line while agents work.
EMPTY_NEEDS = "Nothing: agents are working."
# Needs attention's empty-section line on a ready PR.
EMPTY_READY = "Nothing: ready to merge."
# Needs attention's ready line on a PR merging into another PR's branch, that PR's number in {}.
AFTER = "Nothing: ready to merge after #{}."
# EMPTY_READY of a PR the user approves before the merge.
EMPTY_APPROVE = "Nothing: ready to approve and merge."
# AFTER of a PR the user approves before the merge.
APPROVE_AFTER = "Nothing: ready to approve and merge after #{}."
# AFTER and APPROVE_AFTER of any number.
EMPTY_AFTER = re.compile("|".join(r"\d+".join(map(re.escape, line.split("{}"))) for line in (AFTER, APPROVE_AFTER)))
# The empty-section line of a list holding no entry yet.
EMPTY_LIST = "Nothing yet."
# The empty-section line of a list that empties again.
EMPTY_AGAIN = "Nothing open."
# A PR body's sections, in order.
PR_SECTIONS = (NEEDS_ATTENTION, "Delivers", "Verification", "Decisions", "Review")
# Any empty-section line epc writes.
EMPTY = re.compile("|".join([*map(re.escape, (EMPTY_NEEDS, EMPTY_READY, EMPTY_APPROVE, EMPTY_LIST, EMPTY_AGAIN)),
                              EMPTY_AFTER.pattern]))


def ready_line(after=None, approve=False):
    """Needs attention's ready line; after: the number of the open PR whose branch the PR merges
    into; approve: the user approves the PR before the merge."""
    if after is None:
        return EMPTY_APPROVE if approve else EMPTY_READY
    return (APPROVE_AFTER if approve else AFTER).format(after)


def lines_of(body):
    """(the body's lines, its newline): \\r\\n where the body holds one."""
    newline = "\r\n" if "\r\n" in body else "\n"
    return body.replace("\r\n", "\n").split("\n"), newline


def normalised(body):
    """The body with \\n line endings and no trailing whitespace on a line or at its end, as two bodies
    compare after the host's round trip."""
    return "\n".join(line.rstrip() for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")).rstrip()


def unfenced(lines):
    """The index of each line outside a fenced block, its fence lines left out too."""
    out, fence = [], None
    for index, line in enumerate(lines):
        opened = FENCE.match(line)
        if fence:
            if opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence) \
                    and not line.strip().strip(fence[0]):
                fence = None
        elif opened:
            fence = opened.group(1)
        else:
            out.append(index)
    return out


def sections(lines):
    """The index each section opens at: the text ahead of the first heading where it holds any,
    then each # or ## heading outside a fenced block."""
    starts = [index for index in unfenced(lines) if HEADING.match(lines[index])]
    if any(line.strip() for line in lines[:starts[0] if starts else len(lines)]):
        starts.insert(0, 0)
    return starts


def section(lines, name):
    """(the index of the heading of the section titled name, the index the next section opens
    at); None without one."""
    starts = [index for index in unfenced(lines) if HEADING.match(lines[index])]
    for at, start in enumerate(starts):
        if lines[start].lstrip("#").strip() == name:
            return start, starts[at + 1] if at + 1 < len(starts) else len(lines)
    return None


def marker_lines(lines, marker):
    """The indexes of the lines outside fenced blocks that are marker; refuses a count besides 0
    and 2."""
    found = [index for index in unfenced(lines) if lines[index].strip() == marker]
    if len(found) not in (0, 2):
        raise ValueError(f"the body holds {len(found)} {marker} lines; keep one above the part and one below")
    return found


def marked(body, marker):
    """The text between the body's two marker lines; None without them."""
    lines, _ = lines_of(body)
    found = marker_lines(lines, marker)
    return "\n".join(lines[found[0] + 1:found[1]]) if found else None


def put_marked(body, marker, text):
    """The body with text between its marker lines; a body without them gains the marked text
    after its first section."""
    lines, newline = lines_of(body)
    found = marker_lines(lines, marker)
    part = [marker, *text.split("\n"), marker]
    if found:
        out = lines[:found[0]] + part + lines[found[1] + 1:]
    else:
        starts = sections(lines)
        cut = starts[1] if len(starts) > 1 else len(lines)
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        out = head + ([""] if head else []) + part + ([""] if tail else []) + tail
    return newline.join(out)


def with_section(text, name, held):
    """text with the ## section name of PR_SECTIONS holding the lines held: in place of its text,
    else ahead of the first section PR_SECTIONS orders after it, else at the end; held empty drops
    the section."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    if ending:
        lines.pop()
    span = section(lines, name)
    if span is None:
        later = PR_SECTIONS[PR_SECTIONS.index(name) + 1:]
        cut = next((index for index in unfenced(lines) if HEADING.match(lines[index])
                    and lines[index].lstrip("#").strip() in later), len(lines))
        span = cut, cut
    head, tail = trimmed(lines[:span[0]]), trimmed(lines[span[1]:])
    part = [f"## {name}", "", *held] if held else []
    out = head
    for block in (part, tail):
        if block:
            out = out + ([""] if out else []) + block
    return newline.join(out) + ending


def trimmed(lines):
    """lines without blank lines at either end."""
    start = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    end = next((i for i in range(len(lines), start, -1) if lines[i - 1].strip()), start)
    return lines[start:end]


def needs(lines):
    """(index, checked, text) of each item of the Needs attention section of lines; None without the
    section."""
    span = section(lines, NEEDS_ATTENTION)
    if span is None:
        return None
    found = ((index, NEED.fullmatch(lines[index].rstrip())) for index in unfenced(lines) if span[0] < index < span[1])
    return [(index, match.group(2) != " ", match.group(4)) for index, match in found if match]


def boxes(text):
    """(the unchecked texts, the checked texts) of Needs attention."""
    out = (set(), set())
    for _, checked, held in needs(lines_of(text)[0]) or ():
        out[checked].add(held)
    return out


def pending(text):
    """Whether Needs attention holds an unchecked item; None where it holds no list."""
    found = needs(lines_of(text)[0])
    return any(not checked for _, checked, _ in found) if found else None


# A sub-bullet's marker, dropped from a further line of an item's text.
MARKER = re.compile(r"[-*+]\s+")
# The leading bold span of an item's text or a Decision's bullet: its name.
BOLD = re.compile(r"\*\*(.+?)\*\*\s*")


def name_of(text):
    """The name text opens with: its leading bold span, a trailing . or : dropped; None without one."""
    match = BOLD.match(text)
    if not match:
        return None
    held = match.group(1).strip()
    return held[:-1].rstrip() if held.endswith((".", ":")) else held


def unmarked(line):
    """line stripped, a bullet marker opening it dropped."""
    line = line.strip()
    return MARKER.sub("", line, count=1) if MARKER.match(line) else line


def put_need(text, name, item):
    """text with item unchecked under Needs attention, its first line following `**<name>.** ` and
    each further line an indented sub-bullet: after the last item's sub-bullets, in place of an
    empty-section line; a body without the section gains it ahead of its first ## heading, at its
    end without one. Unchanged where an unchecked item of name holds item; raises ValueError, naming
    the items' names, where an item of name holds another text or is checked. An empty-section line
    under a list gives way to item."""
    first, *details = item.split("\n")
    details = [unmarked(detail) for detail in details]
    block = [f"- [ ] **{name}.** {first}", *(f"  - {detail}" for detail in details)]
    lines, newline = lines_of(text)
    found = needs(lines)
    if not found:
        return put_first(text, block)
    starts = {index for index, _, _ in found}

    def below(index):
        """The index past the sub-bullets of the item at index."""
        after = index + 1
        while after < len(lines) and after not in starts and lines[after][:1].isspace() and lines[after].strip():
            after += 1
        return after

    names = ", ".join(held for held in (name_of(held) for _, _, held in found) if held)
    for index, checked, held in found:
        if name_of(held) != name:
            continue
        if checked:
            raise ValueError(f"the item {name} is checked; the items' names: {names}; pass another name")
        own = [unmarked(line) for line in lines[index + 1:below(index)]]
        if BOLD.sub("", held, count=1).rstrip() != first or own != details:
            raise ValueError(f"the item {name} holds another text; the items' names: {names}; pass another name")
        return text
    after = below(found[-1][0])
    lines[after:after] = block
    free = set(unfenced(lines))
    span = section(lines, NEEDS_ATTENTION)
    held = any(index in free and EMPTY.fullmatch(lines[index].strip()) for index in range(span[0] + 1, span[1]))
    return put_first(newline.join(lines), []) if held else newline.join(lines)


def put_first(text, first, last=()):
    """text with the lines first opening Needs attention and the lines last closing it, its
    empty-section lines dropped; a body without the section gains it ahead of its first ## heading,
    at its end without one."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    span = section(lines, NEEDS_ATTENTION)
    if span is None:
        heads = [index for index in unfenced(lines) if lines[index].startswith("## ")]
        cut = heads[0] if heads else len(lines)
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        return newline.join(head + ([""] if head else []) + [f"## {NEEDS_ATTENTION}", "", *blocks(first, last)]
                            + ([""] + tail if tail else [])) + ending
    start, end = span
    free = set(unfenced(lines))
    rest = trimmed([line for index, line in enumerate(lines[start + 1:end], start + 1)
                    if index not in free or not EMPTY.fullmatch(line.strip())])
    part = [lines[start], "", *blocks(first, rest, last), *([""] if end < len(lines) else [])]
    return newline.join(lines[:start] + part + lines[end:]) + (ending if end == len(lines) else "")


def blocks(*held):
    """The lines of each nonempty block of held, a blank line between two."""
    out = []
    for block in held:
        if block:
            out += [*([""] if out else []), *block]
    return out


def put_ready(text, line):
    """text with line, a ready line, under Needs attention: below its list, else as its empty-section
    line."""
    return put_first(text, [], [line]) if needs(lines_of(text)[0]) else put_first(text, [line])


def check_need(text, name):
    """(text with the item of name checked, whether it was checked before, the count left
    unchecked). Raises ValueError, naming the unchecked names, where no item holds name."""
    lines, newline = lines_of(text)
    found = needs(lines) or []
    unchecked = [held.rstrip() for _, checked, held in found if not checked]
    named = [name_of(held) for held in unchecked if name_of(held)]
    unnamed = [held for held in unchecked if not name_of(held)]
    matches = [(index, checked) for index, checked, held in found if name_of(held) == name]
    if not matches:
        raise ValueError(f"no item under {NEEDS_ATTENTION} is named {name}; the unchecked names: "
                         f"{', '.join(named) or 'none'}" + (f"; unchecked without a name: {'; '.join(unnamed)}: "
                                                           "give each a name, - [ ] **<name>.** <text>"
                                                           if unnamed else ""))
    left = sum(not checked for _, checked, _ in found)
    index, checked = matches[0]
    if checked:
        return text, True, left
    match = NEED.fullmatch(lines[index].rstrip())
    lines[index] = f"{match.group(1)}x{match.group(3)}{match.group(4)}"
    return newline.join(lines), False, left - 1


DECISIONS = "Decisions"
# A topic group's opening line under Decisions; its topic.
TOPIC = re.compile(r"<details>\s*<summary>\s*<b>(.*?)</b>\s*</summary>\s*")
GROUP_END = re.compile(r"</details>\s*")
# A Decision: a bullet at the line's start.
DECISION = re.compile(r"[-*+]\s+(.*)")
# An ordered list's entry at the line's start, which no Decision opens.
ORDERED = re.compile(r"\d+[.)]\s+.*")
# The heading of a task's section or of a PR's Review: a new Decisions section goes ahead of the first.
AFTER_DECISIONS = re.compile(r"##\s+(\S+#\d+\.\d+\s.*|Review)\s*")


def decision_lines(name, text):
    """The lines of the Decision name holding text: its first line after `- **<name>.** `, later lines
    indented two spaces, a table after a blank line."""
    held = trimmed(text.replace("\r\n", "\n").split("\n"))
    if not held:
        raise ValueError("the Decision's text is empty; pass its text")
    first, *rest = held
    out = [f"- **{name}.** {first.strip()}"]
    later = textwrap.dedent("\n".join(rest)).split("\n") if rest else []
    free = set(unfenced(later))
    for index, line in enumerate(later):
        if index in free and line.startswith("|") and out[-1].strip() and not out[-1].lstrip().startswith("|"):
            out.append("")
        out.append(f"  {line}" if line.strip() else "")
    return out


def decisions(lines, span):
    """(the groups, the Decisions) of the Decisions section at span: each group [topic, the index of
    its opening line, the index of its </details> line]; each Decision (name or None, the index of
    its bullet, the index past its last nonblank line). Raises ValueError, naming the line, for an
    ordered list's entry and for unindented text right after a Decision."""
    free = set(unfenced(lines))

    def bound(index):
        line = lines[index]
        return index in free and line.strip() and not line[:1].isspace() and not line.startswith("|")

    groups, found, group = [], [], None
    index = span[0] + 1
    while index < span[1]:
        line = lines[index]
        opened, closed = TOPIC.fullmatch(line), GROUP_END.fullmatch(line)
        bullet = DECISION.fullmatch(line.rstrip()) if index in free else None
        if index in free and ORDERED.fullmatch(line.rstrip()):
            raise ValueError(f"the Decisions hold the numbered line {line.strip()!r}; make it a - bullet")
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
            if lines[stop - 1].strip() and after.strip() and not DECISION.fullmatch(after.rstrip()) \
                    and not TOPIC.fullmatch(after) and not GROUP_END.fullmatch(after):
                raise ValueError(f"the Decisions hold the line {after.strip()!r} right after a Decision; indent the line two "
                                 "spaces under that Decision, or put a blank line ahead of the line")
            index = stop
            continue
        index += 1
    return groups, found


def put_decision(text, name, held, topic=None):
    """text with the Decision name holding held, as decision_lines gives: in place of the Decision of
    name, else last, or last in the topic group topic names where the Decisions hold groups; a body
    without the Decisions section gains it ahead of its first task section or Review, at its end
    without one. Raises ValueError, naming the groups, for a new name without a group topic names."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    if ending:
        lines.pop()
    new = decision_lines(name, held)
    span = section(lines, DECISIONS)
    if span is None and topic is not None:
        raise ValueError("the Decisions hold no topic group; drop --topic")
    if span is None:
        heads = [index for index in unfenced(lines) if AFTER_DECISIONS.fullmatch(lines[index])]
        cut = heads[0] if heads else len(lines)
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        return newline.join(head + ([""] if head else []) + [f"## {DECISIONS}", "", *new]
                            + ([""] + tail if tail else [])) + ending
    groups, found = decisions(lines, span)
    at = next(((start, stop) for held_name, start, stop in found if held_name == name), None)
    if at is None:
        topics = ", ".join(topic for topic, _, _ in groups)
        if groups and topic is None:
            raise ValueError(f"the Decisions hold the topic groups {topics}; pass --topic <topic>")
        if topic is not None and not groups:
            raise ValueError("the Decisions hold no topic group; drop --topic")
        if groups:
            group = next((group for group in groups if group[0] == topic.strip()), None)
            if group is None:
                raise ValueError(f"no topic group is named {topic}; the groups: {topics}")
            inside = [stop for _, start, stop in found if group[1] < start < group[2]]
            at = (inside[-1], inside[-1]) if inside else (group[1] + 1, group[1] + 1)
        elif found:
            at = (found[-1][2], found[-1][2])
        else:
            free = set(unfenced(lines))
            rest = trimmed([lines[index] for index in range(span[0] + 1, span[1])
                            if index not in free or not EMPTY.fullmatch(lines[index].strip())])
            part = [lines[span[0]], "", *rest, *([""] if rest else []), *new, *([""] if span[1] < len(lines) else [])]
            return newline.join(lines[:span[0]] + part + lines[span[1]:]) + ending
    start, stop = at
    if start < stop and lines[stop - 1].lstrip().startswith("|") and not parted(new[-1]):
        ahead = next((index for index in range(stop, len(lines)) if lines[index].strip()), len(lines))
        if ahead < len(lines) and DECISION.fullmatch(lines[ahead].rstrip()):
            stop = ahead
    after = lines[stop] if stop < len(lines) else ""
    lines[start:stop] = [*([""] if parted(lines[start - 1]) else []), *new,
                         *([""] if parted(after) or after.strip() and parted(new[-1]) else [])]
    return newline.join(lines) + ending


def parted(line):
    """Whether a Decision next to line takes a blank line between: a table row, or text that opens
    no bullet and is not indented."""
    return line.lstrip().startswith("|") or bool(line.strip()) and not line[:1].isspace() \
        and not DECISION.fullmatch(line)


def held_decisions(text):
    """(name -> the text of each named Decision under text's Decisions, as put_decision takes it: its
    bullet past the bold name, then its later lines; the lines of each Decision without a name, and
    each other line of text, stripped). Raises ValueError as decisions does."""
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
            first = DECISION.fullmatch(lines[start].rstrip()).group(1)
            named_text[name] = "\n".join([first[BOLD.match(first).end():], *lines[start + 1:stop]])
    unnamed += [lines[index].strip() for index in range(span[0] + 1, span[1])
                if index not in covered and lines[index].strip() and not EMPTY.fullmatch(lines[index].strip())
                and not TOPIC.fullmatch(lines[index]) and not GROUP_END.fullmatch(lines[index])]
    return named_text, unnamed
