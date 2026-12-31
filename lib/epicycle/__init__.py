"""The rules behind the kit's hooks and commands."""

from __future__ import annotations

import errno
import io
import os
import select
import stat
import sys

# Checked ahead of each other import of epicycle, so this file parses on an older Python.
PYTHON_FLOOR = (3, 11)
# The exit status of an epc lock that ran no command.
LOCK_REFUSED = 75
HELP = (["-h"], ["--help"])
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    from _typeshed import ReadableBuffer


class Stream(io.FileIO):
    """The descriptor under stdout or stderr, whose writes wait for room and outlive its reader:
    once a write finds the reader gone, the descriptor is the null device."""

    def write(self, data: ReadableBuffer) -> int:
        try:
            while (written := super().write(data)) is None:  # full and non-blocking
                select.select([], [self], [])
            return written
        except OSError as error:
            # A terminal that has closed gives EIO; isatty is then false on some systems.
            closed = error.errno == errno.EIO and stat.S_ISCHR(os.fstat(self.fileno()).st_mode)
            if not (closed or isinstance(error, BrokenPipeError)):
                raise
            # The processes this one starts later inherit the null device too.
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, self.fileno())
            os.close(null)
            return super().write(data)


def set_streams(outlive: bool = True) -> None:
    """Makes stdout and stderr print a character their encoding lacks as a backslash escape.
    outlive: replaces both with streams over a Stream, so no write fails for a gone reader.
    Call it before the modules that bind a default to a stream load."""
    for name in ("stdout", "stderr"):
        old = getattr(sys, name)
        if old is None:  # the descriptor was closed at the start
            continue
        if not outlive:
            old.reconfigure(errors="backslashreplace")
            continue
        stream = io.TextIOWrapper(
            io.BufferedWriter(Stream(old.fileno(), "w", closefd=False)),
            encoding=old.encoding,
            errors="backslashreplace",
            line_buffering=old.line_buffering or old.write_through,
        )
        setattr(sys, name, stream)


def python_refusal() -> str | None:
    """The line refusing the running Python; None where it meets PYTHON_FLOOR."""
    if sys.version_info[:2] >= PYTHON_FLOOR:
        return None
    return "epc: needs Python %d.%d or later; python3 is %d.%d.%d" % (
        *PYTHON_FLOOR,
        *sys.version_info[:3],
    )


def refused_status(argv: list[str]) -> int:
    """The exit status of a command that epc refuses or fails to run.
    An agent reads any status of the guard but 2 as a pass."""
    return {"guard": 2, "lock": LOCK_REFUSED}.get(argv[0] if argv else "", 1)


def serve(argv: list[str], asks: bool) -> int:
    """Runs the command with this kit.
    asks: after an upgrade the command ends with the request for epc sync.
    guard and hook run on every agent command and git hook: each loads only its own modules."""
    name, rest = argv[0] if argv else "", argv[1:]
    if name == "lock":
        from . import lock

        return lock.main(rest)
    if name == "guard" and rest not in HELP:
        from . import guard

        return guard.main(rest, sys.stdin.buffer)
    if name == "gh-shim" and rest:
        from . import shim

        return shim.gh(rest[1:], rest[0])
    from . import launcher

    if argv == ["--version"]:
        return launcher.print_version()
    launcher.refuse_gone_folder()
    if name == "hook" and rest not in HELP:
        return launcher.run_hook(rest)
    from . import cli

    status = cli.main(argv)
    if asks:
        launcher.ask_sync()
    return status


def report(argv: list[str], error: BaseException) -> bool:
    """Prints the line of a refusal or of a failed system call; False for any other error."""
    from . import config
    from . import launcher
    from . import layout
    from . import style

    if isinstance(error, OSError):
        said = layout.os_reason(error)
    elif isinstance(error, (config.ConfigError, launcher.Failure, layout.LayoutError)):
        said = str(error)
    else:
        return False
    command = ["gh shim"] if argv[:1] == ["gh-shim"] else argv[:1]
    style.error(" ".join(("epc", *command)), said)
    return True


def guard_status(run: Callable[[], int]) -> int:
    """run's exit status, 0 or 2; 2, which blocks, for any other and for an error."""
    try:
        status = run()
        if status in (0, 2):
            return status
        said = f"exit status {status}"
    except BaseException as error:
        said = " ".join(f"{type(error).__name__}: {error}".split())
    try:
        print(f"epc guard: the guard failed ({said})", file=sys.stderr)
    except OSError:
        sys.stderr = None  # Python then has nothing to flush at exit.
    return 2


def main(argv: list[str], installed: bool = False) -> int:
    """Runs an epc command, each one of them, and returns its exit status.
    installed: after an upgrade the command asks for epc sync."""
    refusal = python_refusal()
    if refusal:
        print(refusal, file=sys.stderr)
        return refused_status(argv)

    if argv[:1] == ["guard"] and argv[1:] not in HELP:
        return guard_status(lambda: serve(argv, asks=installed))
    helps = argv[1:] in HELP
    # epc lock hands its command the caller's streams.
    if argv[:1] != ["lock"] or helps:
        # autopilot and watch end once their reader has gone:
        # autopilot records a line as shown only after it has printed it.
        set_streams(outlive=argv[:1] not in (["autopilot"], ["watch"]) or helps)
    try:
        return serve(argv, asks=installed)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        if not report(argv, error):
            raise
        return refused_status(argv)


def launch() -> int:
    """The epc command that pipx, pip or uv installs.
    The package holds this file as epicycle_kit.lib.epicycle.
    The kit's modules load as epicycle alone, so that each of their classes exists once."""
    lib = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if os.path.exists(os.path.join(os.path.dirname(lib), ".git")):
        sys.dont_write_bytecode = True  # an editable install runs a checkout
    sys.path.insert(0, lib)
    import epicycle

    return epicycle.main(sys.argv[1:], installed=True)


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
