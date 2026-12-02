"""Fixture guard rules, used by bin/guard-git-command and importable by consumer scripts."""

REVISION = 2
BLOCKED = ("--no-verify", "push --force", "reset --hard")


def blocked_reason(command):
    for pattern in BLOCKED:
        if pattern in command:
            return f"refusing a command containing {pattern!r}"
    return None
