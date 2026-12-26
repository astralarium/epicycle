"""The rules behind the kit's hooks and commands."""

from __future__ import annotations

import sys

# An entry checks it ahead of its other imports of epicycle,
# so this file parses on an older Python.
PYTHON_FLOOR = (3, 11)


def python_refusal() -> str | None:
    """The line refusing the running Python; None where it meets PYTHON_FLOOR."""
    if sys.version_info[:2] >= PYTHON_FLOOR:
        return None
    return "epc: needs Python %d.%d or later; python3 is %d.%d.%d" % (
        *PYTHON_FLOOR,
        *sys.version_info[:3],
    )
