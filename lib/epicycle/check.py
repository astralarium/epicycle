"""The pre-commit check and the verification of a checkout's marked blocks.

Usage: python3 -m epicycle.check [<checkout>]   the verification of <checkout>
(default: the current directory's checkout)
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from functools import partial
from pathlib import Path

from . import config
from . import environment
from . import launcher
from . import layout
from .git import branch_config
from .git import read_git

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

KIT = Path(__file__).resolve().parent.parent.parent
CORE = "core"
STYLE = "style"
AGENTS_MD = "AGENTS.md"
# blocks that only AGENTS.md holds
AGENTS_MD_BLOCKS = (CORE, STYLE)
CLAUDE_MD = "CLAUDE.md"
AGENTS_IMPORT = re.compile(r"(?:^|\s)@(?:\./)?AGENTS\.md(?=\s|$)")
VERIFY_SKILL = ".claude/skills/verify/SKILL.md"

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


def words(text: str) -> list[str]:
    """The words of Markdown text with whitespace, markup and escapes aside; code spans literal."""
    out, paragraph = [], []
    for line in text.splitlines() + [""]:
        line = line.strip()
        if not line:
            out += paragraph_words(" ".join(paragraph))
            paragraph = []
        elif not (RULE.fullmatch(line) or ("-" in line and SEPARATOR_ROW.fullmatch(line))):
            markup = LINE_MARKUP.match(line)
            assert markup is not None
            paragraph.append(line[markup.end() :])
    return out


def paragraph_words(text: str) -> list[str]:
    """The words of one paragraph, its lines joined, so a code span may wrap."""
    out, at = [], 0
    for span in [*CODE_SPAN.finditer(text), None]:
        prose = text[at : span.start() if span else len(text)]
        prose = ESCAPE.sub(r"\1", CELL_BORDER.sub(" ", prose))
        out += [w for w in (EMPHASIS.sub("", w) for w in prose.split()) if w]
        if span:
            out.append("`" + " ".join(span.group(2).split()) + "`")
            at = span.end()
    return out


def first_difference(kit: list[str], here: list[str]) -> str:
    for i, (a, b) in enumerate(zip(kit, here)):
        if a != b:
            return f'at word {i + 1}: "{a}" in the kit, "{b}" here'
    if len(kit) > len(here):
        return f'at word {len(here) + 1}: "{kit[len(here)]}" in the kit, the block ends here'
    return f'at word {len(kit) + 1}: the kit block ends, "{here[len(kit)]}" here'


class Block:
    def __init__(self, name: str, start: int, end: int) -> None:
        self.name, self.start, self.end = name, start, end


def split_code(lines: list[str]) -> tuple[list[tuple[int, str]], int | None]:
    """([(index, line without its newline)]
    of the lines outside fenced code blocks and their fences,
    the index of the opening line of a fence the file leaves open, else None)."""
    outside, fence, opened = [], None, None
    for i, line in enumerate(lines):
        line = line.rstrip("\r\n")
        opens = FENCE.match(line)
        if opens and opens.group(1)[0] == "`" and "`" in line[opens.end() :]:
            opens = None  # a backtick fence's info string holds no backtick
        if fence:
            if (
                opens
                and opens.group(1)[0] == fence[0]
                and len(opens.group(1)) >= len(fence)
                and not line[opens.end() :].strip()
            ):
                fence = None
            continue
        if opens:
            fence, opened = opens.group(1), i
            continue
        outside.append((i, line))
    return outside, opened if fence else None


def outside_code(lines: list[str]) -> list[tuple[int, str]]:
    return split_code(lines)[0]


def is_kit(root: Path) -> bool:
    return (root / "bin" / "epc").is_file() and (root / "lib" / "epicycle").is_dir()


def copy_block(name: str) -> str:
    """The fix for a block epc install does not write."""
    return f"copy the block's text from the kit's blocks/{name}.md between its markers"


def block_fix(
    primary: Path, rel: str, name: str, lacks: bool, of: str | None = None, own: bool = False
) -> str:
    """What puts right a marked block of the file rel in the repo whose primary checkout is primary.
    lacks, for a block the kit has none of;
    of names the task worktree's owner, the repo by default;
    own, a head compared with its own blocks/ as the kit's is.
    epc install refuses in the kit's own checkout and a lacked block,
    and skips a git-ignored file."""
    own = own or is_kit(primary)
    where = "" if own else f" in a task worktree of {of or primary.name}"
    if lacks:
        return f"delete its markers{where}"
    if own or read_git("check-ignore", "-q", rel, cwd=primary) is not None:
        return copy_block(name)
    return f"run `epc install`{where}"


def find_blocks(rel: str, lines: list[str]) -> list[Block]:
    """Raises on an unpaired or crossed marker."""
    found, open_at = [], None
    for i, line in outside_code(lines):
        match = MARKER.fullmatch(line)
        if not match:
            continue
        if open_at is None:
            open_at = (match.group(1), i)
        elif match.group(1) != open_at[0]:
            raise config.ConfigError(
                f"{rel}:{open_at[1] + 1}: block {open_at[0]} is closed by a "
                f"{match.group(1)} marker at line {i + 1}; make the two markers name one block"
            )
        else:
            found.append(Block(open_at[0], open_at[1], i))
            open_at = None
    if open_at:
        raise config.ConfigError(
            f"{rel}:{open_at[1] + 1}: block {open_at[0]} has no closing marker; "
            "add it after the block's text"
        )
    return found


SECTION = re.compile(r" {0,3}(##(\s|$)|<!--)")


def block_body(text: str, newline: str) -> list[str]:
    """The lines between a block's markers: text set off from each marker by a blank line."""
    return [newline, *(line + newline for line in text.rstrip("\n").split("\n")), newline]


def with_block(lines: list[str], name: str, text: str) -> list[str]:
    """The lines with the block name holding text added before the first section,
    else before a fence left open to the end, else at the end, set off by blank lines."""
    outside, opened = split_code(lines)
    at = next(
        (i for i, line in outside if SECTION.match(line)), len(lines) if opened is None else opened
    )
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    before, after = list(lines[:at]), lines[at:]
    if before and not before[-1].endswith("\n"):
        before[-1] += newline
    marker = f"<!-- epicycle:{name} -->{newline}"
    block = [marker, *block_body(text, newline), marker]
    gap_before = [newline] if before and before[-1].strip() else []
    gap_after = [newline] if after and after[0].strip() else []
    return before + gap_before + block + gap_after + after


def read_lines(root: str | Path, rel: str, why: str = "") -> list[str]:
    """[] for a missing file;
    why prefixes the reason of the failure for a file that is not UTF-8."""
    try:
        with open(Path(root) / rel, encoding="utf-8", newline="") as f:
            return f.readlines()
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as error:
        raise config.ConfigError(
            f"{rel}: {why}is not valid UTF-8 ({error.reason} at byte {error.start})"
        )


def block_problems(
    rel: str,
    lines: list[str],
    found: list[Block],
    texts: dict[str, str],
    at: str,
    fix: Callable[[str, str, bool], str] | None = None,
) -> list[str]:
    """fix, block_fix for a repo, ends each line from
    (rel, the block's name, whether the kit lacks the block)."""
    problems = []
    for block in found:
        where = f"{rel}:{block.start + 1}"
        if block.name not in texts:
            end = f"; {fix(rel, block.name, True)}" if fix else ""
            problems.append(f"{where}: block {block.name} is not in {at}{end}")
            continue
        kit, here = words(texts[block.name]), words("".join(lines[block.start + 1 : block.end]))
        if kit != here:
            end = f"; {fix(rel, block.name, False)}" if fix else ""
            problems.append(
                f"{where}: block {block.name} differs from {at} {first_difference(kit, here)}{end}"
            )
    return problems


def kit_blocks(kit: str | Path) -> dict[str, str]:
    folder = Path(kit) / "blocks"
    if not folder.is_dir():
        raise config.ConfigError(f"the kit at {kit} has no blocks/")
    return {path.stem: path.read_text(encoding="utf-8") for path in sorted(folder.glob("*.md"))}


def pinned_blocks(workspace: layout.Workspace, version: str | None) -> tuple[dict[str, str], str]:
    """({block name: text}, where they come from) of the kit at version;
    with no version, of the kit the workspace pins."""
    if version:
        tree = launcher.version_tree(workspace.root, version)
        if tree is None:
            raise config.ConfigError(
                f"the version folder {Path(workspace.root) / layout.VERSIONS / version} is "
                "missing; run `epc install` in the checkout"
            )
    else:
        try:
            tree = launcher.pinned_tree(workspace)
        except launcher.Failure as error:
            raise config.ConfigError(str(error)) from None
    return kit_blocks(tree), f"the kit's blocks/ at {tree}"


def decoded(rel: str, data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise config.ConfigError(
            f"{rel}: is not valid UTF-8 ({error.reason} at byte {error.start})"
        )


def lines_of(rel: str, data: bytes) -> list[str]:
    return io.StringIO(decoded(rel, data), newline="").readlines()


def commit_files(repository: str | Path, commit: str, rels: list[str]) -> dict[str, bytes]:
    """{rel: its bytes} of each file of rels that commit holds; links within its tree followed."""
    asked = "".join(f"{commit}:{rel}\n" for rel in rels).encode()
    run = subprocess.run(
        ["git", "cat-file", "--batch", "--follow-symlinks"],
        input=asked,
        cwd=repository,
        capture_output=True,
        env=config.project_env(),
    )
    if run.returncode != 0:
        said = run.stderr.decode(errors="replace").strip() or f"exit {run.returncode}"
        raise config.ConfigError(f"git cat-file in {repository}: {said}")
    found, at = {}, 0
    for rel in rels:
        end = run.stdout.index(b"\n", at)
        fields, at = run.stdout[at:end].split(b" "), end + 1
        if fields[-1] in (b"missing", b"ambiguous"):
            continue
        size = int(fields[1] if len(fields) == 2 else fields[2])
        if fields[1:2] == [b"blob"]:
            found[rel] = run.stdout[at : at + size]
        at += size + 1
    return found


def commit_blocks(repository: str | Path, commit: str) -> tuple[dict[str, str], str]:
    """(the block texts, the kit's name)"""
    listed = subprocess.run(
        ["git", "ls-tree", "-z", commit, "--", "blocks/"],
        cwd=repository,
        capture_output=True,
        env=config.project_env(),
    )
    rels = [
        entry.split(b"\t", 1)[1].decode()
        for entry in listed.stdout.split(b"\0")
        if b"\t" in entry and entry.split(b" ")[1] == b"blob" and entry.endswith(b".md")
    ]
    if listed.returncode != 0 or not rels:
        raise config.ConfigError(f"the kit at commit {launcher.short(commit)} has no blocks/")
    return (
        {
            Path(rel).stem: decoded(rel, data)
            for rel, data in commit_files(repository, commit, rels).items()
        },
        f"the blocks/ of commit {launcher.short(commit)}",
    )


def commit_pin(repository: str | Path, commit: str) -> tuple[str | None, bool]:
    """(the version commit's epicycle.json pins or None,
    whether commit holds the kit itself: bin/epc and an epicycle.json pinning nothing)."""
    kit = launcher.COMMAND.as_posix()
    files = commit_files(repository, commit, [layout.CONFIG, kit])
    try:
        data = json.loads(files.get(layout.CONFIG, b"{}").decode("utf-8"))
    except ValueError:
        data = {}
    version = data.get("version") if isinstance(data, dict) else None
    version = version if isinstance(version, str) and version else None
    return version, version is None and layout.CONFIG in files and kit in files


def held_files(
    root: str | Path, commit: str | None = None
) -> list[tuple[str, list[str] | config.ConfigError]]:
    """[(rel, its lines or the ConfigError reading them)];
    of commit when given, else of the working tree at root."""
    if commit:
        found = commit_files(root, commit, [AGENTS_MD, VERIFY_SKILL])
        out = []
        for rel, data in found.items():
            try:
                out.append((rel, lines_of(rel, data)))
            except config.ConfigError as error:
                out.append((rel, error))
        return out
    out, seen = [], set()
    for rel in (AGENTS_MD, VERIFY_SKILL):
        path = Path(root) / rel
        if not path.is_file() or path.resolve() in seen:
            continue
        seen.add(path.resolve())
        try:
            out.append((rel, read_lines(root, rel)))
        except config.ConfigError as error:
            out.append((rel, error))
    return out


def verification(
    root: str | Path,
    kit: str | Path | Callable[[], tuple[dict[str, str], str]] = KIT,
    commit: str | None = None,
    fix: Callable[[str, str, bool], str] | None = None,
) -> list[str]:
    """kit: a kit tree; or a function returning (the block texts, the kit's name),
    called once a file holds a marked block."""
    problems, marked = [], []
    for rel, lines in held_files(root, commit):
        try:
            if isinstance(lines, config.ConfigError):
                raise lines
            marked.append((rel, lines, find_blocks(rel, lines)))
        except config.ConfigError as error:
            problems.append(str(error))
    if not isinstance(kit, (str, Path)):
        if not any(found for _, _, found in marked):
            return problems
        texts, at = kit()
    else:
        texts = kit_blocks(kit)
        at = (
            "the kit's blocks/"
            if Path(root).resolve() == Path(kit).resolve()
            else f"the kit's blocks/ at {kit}"
        )
    for rel, lines, found in marked:
        problems += block_problems(rel, lines, found, texts, at, fix)
    return problems


def joined_ref(checkout: str | Path) -> str | None:
    """The ref of the branch the checkout's work joins: a task's feature, a feature's base,
    else origin's default branch.
    None for a task whose folder names no local branch."""
    try:
        place = layout.locate(checkout)
    except layout.LayoutError:
        return None
    if place is not None and place.kind == "task":
        ref = f"refs/heads/{place.folder}"
        listed = read_git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=checkout) or ""
        return ref if place.folder and ref in listed.splitlines() else None
    if place is not None and place.kind == "feature":
        head = read_git("symbolic-ref", "-q", "HEAD", cwd=checkout)
        if head:
            branch = head.removeprefix("refs/heads/")
            base = branch_config(checkout, branch, config.BASE_KEY)
            for ref in (f"refs/remotes/origin/{base}", f"refs/heads/{base}") if base else ():
                if read_git("rev-parse", "--verify", "-q", ref, cwd=checkout) is not None:
                    return ref
    return "refs/remotes/origin/HEAD"


def check_env(kind: str, checkout: str | Path) -> dict[str, str]:
    """The environment of the check of kind, "commit", "feature" or "pr", in checkout.
    Its base is the merge base of HEAD and the branch the work joins, read from local refs;
    unset where git names none.
    A commit's check is handed the index git names to the calling hook."""
    env = config.project_env()
    env[environment.CHECK_KIND.name] = kind
    env.pop(environment.CHECK_BASE.name, None)
    env.pop(environment.CHECK_INDEX.name, None)
    index = environment.GIT_INDEX_FILE.read()
    if kind == "commit" and index:
        # git names it relative to the hook's folder or absolutely, by the form of the commit
        env[environment.CHECK_INDEX.name] = os.path.abspath(index)
    ref = joined_ref(checkout)
    base = read_git("merge-base", "HEAD", ref, cwd=checkout) if ref else None
    if base:
        env[environment.CHECK_BASE.name] = base
    return env


def run() -> int:
    try:
        root = config.checkout_root()
        cfg = config.load(root)
    except config.ConfigError as error:
        print(f"pre-commit: {error}", file=sys.stderr)
        return 1
    if cfg.check_commit is None:
        return 0
    status = subprocess.run(
        cfg.check_commit, shell=True, cwd=root, env=check_env("commit", root)
    ).returncode
    if status != 0:
        print(f"pre-commit: the check `{cfg.check_commit}` failed (exit {status})", file=sys.stderr)
        return 1
    return 0


def main(args: list[str]) -> int:
    try:
        root = config.checkout_root(args[0] if args else None)
        problems = verification(root, fix=partial(block_fix, Path(root)))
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
