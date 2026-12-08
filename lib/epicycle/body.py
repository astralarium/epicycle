"""A PR's or issue's Markdown body: its sections and the part between two marker lines.

Usage: put_marked(body, marker, text) rewrites the marked part; marked(body, marker) reads it;
section(lines, name) finds a section by its heading.

Environment: none.
"""

import re

# A section's heading: # or ##.
HEADING = re.compile(r"#{1,2}\s")
FENCE = re.compile(r"\s{0,3}(`{3,}|~{3,})")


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
