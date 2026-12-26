"""The rules behind the kit's hooks and commands."""

from __future__ import annotations

import sys

# An entry checks it ahead of its other imports of epicycle,
# so this file parses on an older Python.
PYTHON_FLOOR = (3, 11)
TYPE_CHECKING = False
if TYPE_CHECKING:
    from types import ModuleType


def python_refusal() -> str | None:
    """The line refusing the running Python; None where it meets PYTHON_FLOOR."""
    if sys.version_info[:2] >= PYTHON_FLOOR:
        return None
    return "epc: needs Python %d.%d or later; python3 is %d.%d.%d" % (
        *PYTHON_FLOOR,
        *sys.version_info[:3],
    )


# Hidden from ty, which then reports a module that a caller has not declared.
if not TYPE_CHECKING:

    def __getattr__(name: str) -> ModuleType:
        """The submodule name, imported on first use."""
        path = f"{__name__}.{name}"
        try:
            __import__(path)
        except ModuleNotFoundError as error:
            if error.name != path:
                raise
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
        return sys.modules[path]
