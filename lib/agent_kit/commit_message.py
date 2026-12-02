"""Conventional-commit rules: `type(scope): summary`, scopes from `agent-kit.json`.

Header: a known type, known scopes, at most 72 characters, a summary opening lowercase and
ending without a period. The second line is blank. `!` needs a `BREAKING CHANGE:` footer with
text. Headers git writes itself (merges, reverts, fixup!, squash!, amend!) pass as they are.

A `BREAKING CHANGE:` (or `BREAKING-CHANGE:`) footer opens at the start of a line after the
header and runs to the next blank line or the next such footer; its text is its lines joined. A
line shaped like a trailer within it is refused: other trailers go in a paragraph of their own.

The commit-msg hook reads the message before git's cleanup, so it drops `#` lines and what follows
the scissors line, as an editor session's cleanup does; a `#` line given with `-m`, which git
keeps, goes unread. A committed message is read whole.
"""

import re
import subprocess
import sys
from pathlib import Path

from . import config

TYPES = ("feat", "fix", "perf", "refactor", "test", "docs", "build", "ci", "chore", "style", "revert")
MAX_HEADER = 72
SCISSORS = "# ------------------------ >8 ------------------------"
HEADER = re.compile(rf"(?P<type>[a-z]+)(?:\((?P<scopes>{config.SCOPE}(?:,{config.SCOPE})*)\))?(?P<breaking>!)?: "
                    r"(?P<summary>\S.*)")
GIT_GENERATED = re.compile(r"Merge |Revert \"|fixup! |squash! |amend! ")
FOOTER = re.compile(r"BREAKING[ -]CHANGE:(.*)")
TRAILER = re.compile(r"[A-Za-z][A-Za-z0-9-]*: ")
NEEDS_FOOTER = ("`!` needs a `BREAKING CHANGE:` footer naming the change: at a line's start, "
                "its text on that line or the next")
PREFIX = "commit message"

USAGE = """usage: check-commit-message <message file>   (the commit-msg hook)
       check-commit-message --scopes          (prints the allowed scopes)"""


def scopes(root, cfg):
    """scopes.list plus each line scopes.command prints at the root, sorted."""
    found = set(cfg.scope_list)
    if cfg.scope_command:
        run = subprocess.run(cfg.scope_command, shell=True, cwd=root, env=config.project_env(),
                             capture_output=True, text=True)
        if run.returncode != 0:
            raise config.ConfigError(f"scopes.command `{cfg.scope_command}` exited {run.returncode}: "
                                     f"{run.stderr.strip()}")
        printed = [line.strip() for line in run.stdout.splitlines() if line.strip()]
        bad = [config.scope_problem(name) for name in printed if not config.is_scope(name)]
        if bad:
            raise config.ConfigError(f"scopes.command `{cfg.scope_command}` printed " + "; ".join(bad))
        found.update(printed)
    return sorted(found)


def breaking_change(lines):
    """(texts, problems) of a message's `BREAKING CHANGE:` footers: the text of each footer with
    text, in order, and each way the footers break the rules above."""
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
    """A message's lines, trailing blanks dropped; one the hook reads loses its scissors part and
    comment lines, a committed one stays whole."""
    if not committed:
        message = message.split(SCISSORS, 1)[0]
    lines = [line for line in message.splitlines() if committed or not line.startswith("#")]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def check(message, allowed):
    """The rule violations of a commit message; allowed() gives the scopes, asked only for a scoped header."""
    lines = message_lines(message)
    if not lines or not lines[0].strip():
        return ["empty message"]
    header = lines[0]
    if GIT_GENERATED.match(header):
        return []
    match = HEADER.fullmatch(header)
    if not match:
        return [f"header must be `type(scope): summary`, got: {header}"]
    errors = []
    if match["type"] not in TYPES:
        errors.append(f"type `{match['type']}` is not one of: {', '.join(TYPES)}")
    if match["scopes"]:
        known = allowed()
        errors += [f"scope `{scope}` is not one of: {', '.join(known)}"
                   for scope in match["scopes"].split(",") if scope not in known]
    if len(header) > MAX_HEADER:
        errors.append(f"header is {len(header)} characters; the limit is {MAX_HEADER}")
    if match["summary"][0].isupper():
        errors.append("summary starts with an uppercase letter")
    if match["summary"].endswith("."):
        errors.append("summary ends with a period")
    if len(lines) > 1 and lines[1].strip():
        errors.append("second line must be blank")
    errors += breaking_change(lines)[1]
    return errors


def main(argv):
    if len(argv) != 1 or (argv[0].startswith("-") and argv[0] != "--scopes"):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        if argv[0] == "--scopes":
            root = config.checkout_root()
            print("\n".join(scopes(root, config.load(root))))
            return 0
        try:
            message = Path(argv[0]).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise config.ConfigError("message is not valid UTF-8")

        def allowed():
            root = config.checkout_root()
            return scopes(root, config.load(root))

        errors = check(message, allowed)
    except (config.ConfigError, OSError) as error:
        errors = [str(error)]
    for error in errors:
        print(f"{PREFIX}: {error}", file=sys.stderr)
    return 1 if errors else 0
