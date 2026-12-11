"""A PR's or issue's Markdown body: its sections, the part between two marker lines and the
checkbox list of its Needs attention section.

Usage: put_marked(body, marker, text) rewrites the marked part; marked(body, marker) reads it;
section(lines, name) finds a section by its heading; pending(body), boxes(body), put_need(body,
text), put_first(body, lines) and check_need(body, text) read and edit Needs attention.

Environment: none.
"""

import re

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
# The empty-section line of a list holding no entry yet.
EMPTY_LIST = "Nothing yet."
# The empty-section line of a list that empties again.
EMPTY_AGAIN = "Nothing open."
# Any empty-section line epc writes.
EMPTY = re.compile("|".join(map(re.escape, (EMPTY_NEEDS, EMPTY_READY, EMPTY_LIST, EMPTY_AGAIN))))


def lines_of(body):
    """(the body's lines, its newline): \\r\\n where the body holds one."""
    newline = "\r\n" if "\r\n" in body else "\n"
    return body.replace("\r\n", "\n").split("\n"), newline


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


def put_need(text, item):
    """text with item unchecked under Needs attention: its first line the item, each further line
    an indented sub-bullet. An item with the same first line is unchecked and takes these
    sub-bullets in place of its own; a new one follows the last item's sub-bullets, in place of an
    empty-section line; a body without the section gains it ahead of its first ## heading, at its end
    without one."""
    first, *details = item.split("\n")
    details = [MARKER.sub("", detail, count=1) if MARKER.match(detail) else detail for detail in details]
    lines, newline = lines_of(text)
    found = needs(lines)
    if not found:
        return put_first(text, [f"- [ ] {first}", *(f"  - {detail}" for detail in details)])
    starts = {index for index, _, _ in found}

    def below(index):
        """The index past the sub-bullets of the item at index."""
        after = index + 1
        while after < len(lines) and after not in starts and lines[after][:1].isspace() and lines[after].strip():
            after += 1
        return after

    for index, checked, held in found:
        if held.rstrip() == first:
            match = NEED.fullmatch(lines[index].rstrip())
            indent = match.group(1)[:len(match.group(1)) - len(match.group(1).lstrip())]
            line = f"{match.group(1)} {match.group(3)}{match.group(4)}" if checked else lines[index]
            lines[index:below(index)] = [line, *(f"{indent}  - {detail}" for detail in details)]
            return newline.join(lines)
    after = below(found[-1][0])
    lines[after:after] = [f"- [ ] {first}", *(f"  - {detail}" for detail in details)]
    return newline.join(lines)


def put_first(text, first):
    """text with the lines first opening Needs attention, its empty-section lines dropped; a body without
    the section gains it ahead of its first ## heading, at its end without one."""
    lines, newline = lines_of(text)
    ending = newline if len(lines) > 1 and lines[-1] == "" else ""
    span = section(lines, NEEDS_ATTENTION)
    if span is None:
        heads = [index for index in unfenced(lines) if lines[index].startswith("## ")]
        cut = heads[0] if heads else len(lines)
        head, tail = trimmed(lines[:cut]), trimmed(lines[cut:])
        return newline.join(head + ([""] if head else []) + [f"## {NEEDS_ATTENTION}", "", *first]
                            + ([""] + tail if tail else [])) + ending
    start, end = span
    free = set(unfenced(lines))
    rest = trimmed([line for index, line in enumerate(lines[start + 1:end], start + 1)
                    if index not in free or not EMPTY.fullmatch(line.strip())])
    part = [lines[start], "", *first, *([""] + rest if rest else []), *([""] if end < len(lines) else [])]
    return newline.join(lines[:start] + part + lines[end:]) + (ending if end == len(lines) else "")


def check_need(text, wanted=None):
    """(text with one unchecked item checked, that item's text, the count left unchecked): the
    item whose text equals wanted, else the one holding it, case ignored; for None, the one
    unchecked item; (text, None, 0) with none unchecked. Raises ValueError for a body without
    items, and, listing the unchecked items, for no match or several."""
    lines, newline = lines_of(text)
    found = needs(lines)
    if not found:
        raise ValueError(f"it holds no item under {NEEDS_ATTENTION}; pass the item's text in place of --done "
                         "to list it")
    unchecked = [(index, held.rstrip()) for index, checked, held in found if not checked]
    if not unchecked:
        return text, None, 0
    if wanted is None:
        matches = unchecked
    else:
        matches = [entry for entry in unchecked if entry[1].lower() == wanted.lower()] \
            or [entry for entry in unchecked if wanted.lower() in entry[1].lower()]
    if len(matches) != 1:
        listed = "; ".join(held for _, held in unchecked)
        if wanted is None:
            raise ValueError(f"{len(unchecked)} items are unchecked: {listed}; pass the text of one")
        if matches:
            raise ValueError(f"{len(matches)} unchecked items hold {wanted!r}: "
                             f"{'; '.join(held for _, held in matches)}; pass the text of one")
        raise ValueError(f"no unchecked item holds {wanted!r}; the unchecked items: {listed}")
    index, held = matches[0]
    match = NEED.fullmatch(lines[index].rstrip())
    lines[index] = f"{match.group(1)}x{match.group(3)}{match.group(4)}"
    return newline.join(lines), held, len(unchecked) - 1
