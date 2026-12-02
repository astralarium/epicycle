"""Conventional-commit rules: `type(scope): summary`, scopes from `agent-kit.json`.

Header: a known type, known scopes, at most 72 characters, a summary opening lowercase and
ending without a period. The second line is blank. `!` needs a `BREAKING CHANGE:` footer.
Headers git writes itself (merges, reverts, fixup!, squash!, amend!) pass as they are.
"""

import re
import subprocess
import sys
from pathlib import Path

from . import config

TYPES = ("feat", "fix", "perf", "refactor", "test", "docs", "build", "ci", "chore", "style", "revert")
MAX_HEADER = 72
SCISSORS = "# ------------------------ >8 ------------------------"
HEADER = re.compile(r"(?P<type>[a-z]+)(?:\((?P<scopes>[a-z0-9-]+(?:,[a-z0-9-]+)*)\))?(?P<breaking>!)?: (?P<summary>\S.*)")
GIT_GENERATED = re.compile(r"Merge |Revert \"|fixup! |squash! |amend! ")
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
        found.update(line.strip() for line in run.stdout.splitlines() if line.strip())
    return sorted(found)


def check(message, allowed):
    """The rule violations of a commit message; allowed() gives the scopes, asked only for a scoped header."""
    message = message.split(SCISSORS, 1)[0]
    lines = [line for line in message.splitlines() if not line.startswith("#")]
    while lines and not lines[-1].strip():
        lines.pop()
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
    if match["breaking"] and "BREAKING CHANGE:" not in "\n".join(lines[2:]):
        errors.append("`!` needs a `BREAKING CHANGE:` footer naming the change")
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
