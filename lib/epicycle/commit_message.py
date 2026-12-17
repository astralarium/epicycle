"""Conventional-commit rules: `type(scope): summary`, any well-formed scope."""

import re
import sys
from pathlib import Path

from .layout import TASK
from .layout import TASK_FORM

TYPES = ("feat", "fix", "perf", "refactor", "test", "docs", "build", "ci", "chore", "style", "revert")
MAX_HEADER = 72
SCISSORS = "# ------------------------ >8 ------------------------"
# A commit scope: the characters package and directory names use; several are comma-separated.
SCOPE = r"[A-Za-z0-9._-]+"
SCOPE_WORDS = "letters, digits, `.`, `_` and `-`"
HEADER = re.compile(rf"(?P<type>[a-z]+)(?:\((?P<scopes>{SCOPE}(?:,{SCOPE})*)\))?(?P<breaking>!)?: "
                    r"(?P<summary>\S.*)")
# HEADER with any text for scopes, so check names each bad scope beside the header's other errors.
LOOSE_HEADER = re.compile(r"(?P<type>[a-z]+)(?:\((?P<scopes>[^()]*)\))?(?P<breaking>!)?: (?P<summary>\S.*)")
GIT_GENERATED = re.compile(r"Merge |Revert \"|fixup! |squash! |amend! ")
FOOTER = re.compile(r"BREAKING[ -]CHANGE:(.*)")
TRAILER = re.compile(r"[A-Za-z][A-Za-z0-9-]*: ")
TASK_TRAILER = re.compile(r"Task:(.*)", re.IGNORECASE)
NEEDS_FOOTER = ("`!` needs a `BREAKING CHANGE:` footer naming the change: at a line's start, "
                "its text on that line or the next")
PREFIX = "commit message"

USAGE = "usage: check-commit-message <message file>   (the commit-msg hook)"


def breaking_change(lines):
    """(texts, problems) of a message's `BREAKING CHANGE:` footers.
    A footer opens a line after the header and runs to the next blank line or footer;
    its text is its lines joined.
    Problems: `!` without footer text, a trailer-shaped line inside a footer."""
    footers, trailers, current = [], [], None
    for line in lines[1:]:
        opened = FOOTER.match(line)
        if opened:
            current = [opened.group(1).strip()]
            footers.append(current)
        elif current is not None and line.strip():
            current.append(line.strip())
            if TRAILER.match(line):
                trailers.append(line.strip())
        else:
            current = None
    texts = [text for text in (" ".join(part for part in footer if part) for footer in footers) if text]
    problems = [NEEDS_FOOTER] if lines and marks_breaking(lines[0]) and not texts else []
    problems += [f"the `BREAKING CHANGE:` footer holds the trailer `{trailer}`; "
                 "put other trailers in a paragraph of their own" for trailer in trailers]
    return texts, problems


def marks_breaking(header):
    """The header is a conventional-commit header with `!`."""
    match = HEADER.fullmatch(header)
    return bool(match and match["breaking"])


def message_lines(message, committed=False):
    """A message's lines, trailing blanks dropped;
    one the hook reads, before git's cleanup, loses its scissors part and comment lines,
    as an editor session's cleanup does; a committed one stays whole."""
    if not committed:
        message = message.split(SCISSORS, 1)[0]
    lines = [line for line in message.splitlines() if committed or not line.startswith("#")]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def check(message):
    """The rule violations of a commit message.
    Header: a known type, scopes of letters, digits, `.`, `_` and `-`, at most 72 characters,
    a summary opening lowercase and ending without a period; a blank second line.
    `!` needs a `BREAKING CHANGE:` footer.
    A `Task:` trailer names a task, `<repo>#<n>.<k>`.
    Headers git writes itself (merges, reverts, fixup!, squash!, amend!) pass.
    """
    lines = message_lines(message)
    if not lines or not lines[0].strip():
        return ["empty message"]
    header = lines[0]
    if GIT_GENERATED.match(header):
        return []
    match = LOOSE_HEADER.fullmatch(header)
    if not match:
        return [f"header must be `type(scope): summary`, got: {header}"]
    scopes = match["scopes"].split(",") if match["scopes"] is not None else []
    errors = [f"scope `{scope}` is not a scope: a scope holds {SCOPE_WORDS}"
              for scope in scopes if not re.fullmatch(SCOPE, scope)]
    if match["type"] not in TYPES:
        errors.append(f"type `{match['type']}` is not one of: {', '.join(TYPES)}")
    if len(header) > MAX_HEADER:
        errors.append(f"header is {len(header)} characters; the limit is {MAX_HEADER}")
    if match["summary"][0].isupper():
        errors.append("summary starts with an uppercase letter")
    if match["summary"].endswith("."):
        errors.append("summary ends with a period")
    if len(lines) > 1 and lines[1].strip():
        errors.append("second line must be blank")
    errors += breaking_change(lines)[1]
    errors += task_trailers(lines)
    return errors


def task_trailers(lines):
    """The problems of a message's `Task:` trailers, in its last paragraph: each names a task."""
    blank = max((index for index, line in enumerate(lines) if not line.strip()), default=0)
    values = [match[1].strip() for match in map(TASK_TRAILER.fullmatch, lines[blank + 1:] if blank else []) if match]
    return [f"the `Task:` trailer `{value}` names no task; write `Task: {TASK_FORM}`"
            for value in values if not TASK.fullmatch(value)]


def main(argv):
    if len(argv) != 1 or argv[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        errors = check(Path(argv[0]).read_bytes().decode("utf-8"))
    except UnicodeDecodeError:
        errors = ["message is not valid UTF-8"]
    except OSError as error:
        errors = [str(error)]
    for error in errors:
        print(f"{PREFIX}: {error}", file=sys.stderr)
    return 1 if errors else 0
