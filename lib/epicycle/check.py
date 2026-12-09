"""The check pre-commit runs: the verification of the checkout's marked blocks, and in a
workspace the repo's hook shims, then `epicycle.json` check.commit from the checkout root.

The verification compares the marked blocks in `AGENTS.md` and the verify skill, if any, with
the `blocks/` of the kit holding this module, and reads nothing else. The shims are checked
against this kit's text (lib/epicycle/hooks.py).

Usage: python3 -m epicycle.check [<checkout>]   the verification alone, of <checkout> (default:
the current directory's checkout)
"""

import re
import subprocess
import sys
from pathlib import Path

from . import config, hooks, layout

# The kit holding this module: lib/epicycle/check.py.
KIT = Path(__file__).resolve().parent.parent.parent
CONVENTIONS = "conventions"
AGENTS_MD = "AGENTS.md"
# Claude Code's instructions file, which imports AGENTS.md.
CLAUDE_MD = "CLAUDE.md"
AGENTS_IMPORT = re.compile(r"(?:^|\s)@(?:\./)?AGENTS\.md(?=\s|$)")
VERIFY_SKILL = ".claude/skills/verify/SKILL.md"
# Retired block -> the block holding its text.
RETIRED = {"subagents": CONVENTIONS, "prose": CONVENTIONS, "comments": CONVENTIONS, "reviews": CONVENTIONS}

MARKER = re.compile(r" {0,3}<!-- epicycle:([a-z0-9][a-z0-9-]*) -->[ \t]*")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
SEPARATOR_ROW = re.compile(r"\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?")
RULE = re.compile(r"([-*_=])(\s*\1){2,}")
LINE_MARKUP = re.compile(r"(>\s*)*([-*+]\s+|\d+[.)]\s+|#{1,6}\s+)?")
ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
CELL_BORDER = re.compile(r"(?<!\\)\|")
CODE_SPAN = re.compile(r"(`+)(.+?)\1")
# Emphasis delimiters: a run of * or _ opening a word, or closing it before trailing punctuation.
EMPHASIS = re.compile(r"^[*_]+|[*_]+(?=[^\w*_]*$)")


# --- blocks ------------------------------------------------------------------------------


def words(text):
    """The words of Markdown text with whitespace, markup and escapes aside; code spans literal."""
    out, paragraph = [], []
    for line in text.splitlines() + [""]:
        line = line.strip()
        if not line:
            out += paragraph_words(" ".join(paragraph))
            paragraph = []
        elif not (RULE.fullmatch(line) or ("-" in line and SEPARATOR_ROW.fullmatch(line))):
            paragraph.append(line[LINE_MARKUP.match(line).end():])
    return out


def paragraph_words(text):
    """The words of one paragraph, its lines joined, so a code span may wrap."""
    out, at = [], 0
    for span in [*CODE_SPAN.finditer(text), None]:
        prose = text[at:span.start() if span else len(text)]
        prose = ESCAPE.sub(r"\1", CELL_BORDER.sub(" ", prose))
        out += [w for w in (EMPHASIS.sub("", w) for w in prose.split()) if w]
        if span:
            out.append("`" + " ".join(span.group(2).split()) + "`")
            at = span.end()
    return out


def first_difference(kit, here):
    for i, (a, b) in enumerate(zip(kit, here)):
        if a != b:
            return f'at word {i + 1}: "{a}" in the kit, "{b}" here'
    if len(kit) > len(here):
        return f'at word {len(here) + 1}: "{kit[len(here)]}" in the kit, the block ends here'
    return f'at word {len(kit) + 1}: the kit block ends, "{here[len(kit)]}" here'


class Block:
    """One marked block in a project file: the marker lines and the lines between them."""

    def __init__(self, name, start, end):
        self.name, self.start, self.end = name, start, end


def split_code(lines):
    """([(index, line without its newline)] of the lines outside fenced code blocks and their fences,
    the index of the opening line of a fence the file leaves open, else None)."""
    outside, fence, opened = [], None, None
    for i, line in enumerate(lines):
        line = line.rstrip("\r\n")
        opens = FENCE.match(line)
        if opens and opens.group(1)[0] == "`" and "`" in line[opens.end():]:
            opens = None  # a backtick fence's info string holds no backtick
        if fence:
            if opens and opens.group(1)[0] == fence[0] and len(opens.group(1)) >= len(fence) \
                    and not line[opens.end():].strip():
                fence = None
            continue
        if opens:
            fence, opened = opens.group(1), i
            continue
        outside.append((i, line))
    return outside, opened if fence else None


def outside_code(lines):
    return split_code(lines)[0]


def find_blocks(rel, lines):
    """The marker pairs of a file's lines, code blocks aside; raises on an unpaired or crossed marker."""
    found, open_at = [], None
    for i, line in outside_code(lines):
        match = MARKER.fullmatch(line)
        if not match:
            continue
        if open_at is None:
            open_at = (match.group(1), i)
        elif match.group(1) != open_at[0]:
            raise config.ConfigError(f"{rel}:{open_at[1] + 1}: block {open_at[0]} is closed by a "
                                     f"{match.group(1)} marker at line {i + 1}")
        else:
            found.append(Block(open_at[0], open_at[1], i))
            open_at = None
    if open_at:
        raise config.ConfigError(f"{rel}:{open_at[1] + 1}: block {open_at[0]} has no closing marker")
    return found


# The first section of a project file: a level-2 heading or an HTML comment line.
SECTION = re.compile(r" {0,3}(##(\s|$)|<!--)")


def with_block(lines, name, text):
    """The lines with the block name holding text added before the first section, else before a
    fence left open to the end, else at the end, set off by blank lines."""
    outside, opened = split_code(lines)
    at = next((i for i, line in outside if SECTION.match(line)), len(lines) if opened is None else opened)
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    before, after = list(lines[:at]), lines[at:]
    if before and not before[-1].endswith("\n"):
        before[-1] += newline
    marker = f"<!-- epicycle:{name} -->{newline}"
    block = [marker] + [line + newline for line in text.rstrip("\n").split("\n")] + [marker]
    gap_before = [newline] if before and before[-1].strip() else []
    gap_after = [newline] if after and after[0].strip() else []
    return before + gap_before + block + gap_after + after


def read_lines(root, rel, why=""):
    """A project file's lines with their newlines; [] for a missing file. why prefixes the reason
    of the failure for a file that is not UTF-8."""
    try:
        with open(Path(root) / rel, encoding="utf-8", newline="") as f:
            return f.readlines()
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as error:
        raise config.ConfigError(f"{rel}: {why}is not valid UTF-8 ({error.reason} at byte {error.start})")


def retired_block(name, texts):
    """For a retired block whose replacement the kit has: what replaces it; else None."""
    if RETIRED.get(name) in texts:
        return f"retired; the {RETIRED[name]} block replaces it"
    return None


def block_problems(rel, lines, found, texts, at):
    """Each block of a file's found blocks that differs from the kit's texts; at names the kit."""
    problems = []
    for block in found:
        where = f"{rel}:{block.start + 1}"
        if block.name not in texts:
            problems.append(f"{where}: block {block.name} is {retired_block(block.name, texts) or f'not in {at}'}")
            continue
        kit, here = words(texts[block.name]), words("".join(lines[block.start + 1:block.end]))
        if kit != here:
            problems.append(f"{where}: block {block.name} differs from {at} {first_difference(kit, here)}")
    return problems


# --- the verification ----------------------------------------------------------------------


def kit_blocks(kit):
    """The kit's block texts, by name, from its blocks/."""
    folder = Path(kit) / "blocks"
    if not folder.is_dir():
        raise config.ConfigError(f"the kit at {kit} has no blocks/")
    return {path.stem: path.read_text(encoding="utf-8") for path in sorted(folder.glob("*.md"))}


def verification(root, kit=KIT):
    """Each way the marked blocks of `AGENTS.md` and the verify skill differ from the kit's."""
    texts = kit_blocks(kit)
    at = "the kit's blocks/" if Path(root).resolve() == Path(kit).resolve() else f"the kit's blocks/ at {kit}"
    problems, seen = [], set()
    for rel in (AGENTS_MD, VERIFY_SKILL):
        path = Path(root) / rel
        if not path.is_file() or path.resolve() in seen:
            continue
        seen.add(path.resolve())
        try:
            lines = read_lines(root, rel)
            problems += block_problems(rel, lines, find_blocks(rel, lines), texts, at)
        except config.ConfigError as error:
            problems.append(str(error))
    return problems


# --- pre-commit ------------------------------------------------------------------------------


def run(hook="pre-commit"):
    try:
        root = config.checkout_root()
        cfg = config.load(root)
        problems = verification(root)
        if layout.find_workspace(root) is not None:
            problems += hooks.shim_problems(root)
    except (config.ConfigError, layout.LayoutError) as error:
        print(f"{hook}: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"{hook}: {problem}", file=sys.stderr)
    if problems:
        return 1
    if cfg.check_commit is None:
        print(f"{hook}: warning: {config.no_check(root.name, root)}", file=sys.stderr)
        return 0
    status = subprocess.run(cfg.check_commit, shell=True, cwd=root, env=config.project_env()).returncode
    if status != 0:
        print(f"{hook}: the check `{cfg.check_commit}` failed (exit {status})", file=sys.stderr)
        return 1
    return 0


def main(args):
    """The verification of the checkout holding args[0], else the current directory."""
    try:
        root = config.checkout_root(args[0] if args else None)
        problems = verification(root)
    except config.ConfigError as error:
        problems = [str(error)]
    for problem in problems:
        print(f"verification: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"verification: the marked blocks of {root} match the kit's blocks/")
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.exit(main(sys.argv[1:]))
