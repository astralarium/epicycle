"""The rules of this repo's commit headers: `type(scope): summary`, any well-formed scope.

Usage: PYTHONPATH=lib PR_TITLE=<title> PR_NUMBER=<n> python3 .github/commit_message.py
  checks the header that the squash merge of the PR takes, the title with ` (#<n>)`
"""

from __future__ import annotations

import re
import sys

from epicycle import environment

TYPES = (
    "feat",
    "fix",
    "perf",
    "refactor",
    "test",
    "docs",
    "build",
    "ci",
    "chore",
    "style",
    "revert",
)
MAX_HEADER = 72
SCOPE = r"[A-Za-z0-9._@/-]+"
SCOPE_WORDS = "letters, digits, `.`, `_`, `-`, `@` and `/`"
HEADER = re.compile(
    rf"(?P<type>[a-z]+)(?:\((?P<scopes>{SCOPE}(?:,{SCOPE})*)\))?(?P<breaking>!)?: "
    r"(?P<summary>\S.*)"
)
# Any scope text, so check names each bad scope beside the header's other errors,
# and a title with a bad scope keeps its `!`.
LOOSE_HEADER = re.compile(
    r"(?P<type>[a-z]+)(?:\((?P<scopes>[^()]*)\))?(?P<breaking>!)?: (?P<summary>\S.*)"
)


def marks_breaking(header: str) -> bool:
    match = LOOSE_HEADER.fullmatch(header)
    return bool(match and match["breaking"])


def check(header: str) -> list[str]:
    if header.startswith('Revert "'):  # the header that git and the host give a revert
        return []
    match = LOOSE_HEADER.fullmatch(header)
    if not match:
        return [f"header must be `type(scope): summary`, got: {header}"]
    scopes = match["scopes"].split(",") if match["scopes"] is not None else []
    errors = [
        f"scope `{scope}` is not a scope: a scope has only {SCOPE_WORDS}"
        for scope in scopes
        if not re.fullmatch(SCOPE, scope)
    ]
    if match["type"] not in TYPES:
        errors.append(f"type `{match['type']}` is not one of: {', '.join(TYPES)}")
    if len(header) > MAX_HEADER:
        errors.append(f"header is {len(header)} characters; the limit is {MAX_HEADER}")
    if match["summary"][0].isupper():
        errors.append("summary starts with an uppercase letter")
    if match["summary"].endswith("."):
        errors.append("summary ends with a period")
    return errors


def main() -> int:
    env = environment.copy()
    header = f"{env['PR_TITLE']} (#{env['PR_NUMBER']})"
    if errors := check(header):
        print(f"title: {'; '.join(errors)}: edit the PR's title", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
