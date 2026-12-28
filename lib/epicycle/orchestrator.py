"""The name of a workspace's orchestrator: `<login>/<id>`, as an Owner line holds it."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import tempfile
from pathlib import Path

from . import environment
from . import items
from . import layout

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Generator

FILE = f"{layout.LOCAL}/orchestrator"
ID = re.compile(r"[0-9a-f]{8}")


def name(login: str, root: Path | None) -> str | None:
    """None where the workspace at root holds no ID, and for no workspace."""
    held = None if root is None else read_id(root)
    return None if held is None else f"{login}/{held}"


def claim(login: str, root: Path) -> str:
    """The name to write into an Owner line; makes the workspace's ID where it holds none."""
    return f"{login}/{read_id(root) or make_id(root)}"


def same(held: str | None, own: str | None) -> bool:
    """Whether held, the name in an Owner line, is own; False where either is None."""
    return held is not None and own is not None and held.lower() == own.lower()


def names(held: str | None) -> bool:
    """Whether held, the value of an Owner line, names an orchestrator: a login alone names none."""
    login, _, held_id = (held or "").rpartition("/")
    return bool(login) and ID.fullmatch(held_id.lower()) is not None


def read_id(root: Path) -> str | None:
    """The ID that the workspace's file holds; in a cloud session, whose machine and files may go,
    the session's: 8 digits of a hash, as the session's ID itself gives the link to it."""
    if session := environment.REMOTE_SESSION.read():
        return hashlib.sha256(session.encode()).hexdigest()[:8]
    path = root / FILE
    with refusing(path):
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except FileNotFoundError:
            return None
    if not ID.fullmatch(text):
        raise damaged(path)
    return text


def damaged(path: Path) -> items.Failure:
    return items.Failure(
        f"{path} does not have an ID of 8 hex digits; write into it the 8 digits that end the Owner "
        "line of a feature of this workspace, or delete it and run `epc feature take <branch>` "
        "for each such feature"
    )


def make_id(root: Path) -> str:
    """Links a whole file to its name, which fails where another process made the ID first:
    the ID returned is the one every process reads."""
    path = root / FILE
    with refusing(path):
        path.parent.mkdir(exist_ok=True)
        handle, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(secrets.token_hex(4) + "\n")
            with contextlib.suppress(FileExistsError):
                os.link(scratch, path)
        finally:
            os.unlink(scratch)
    made = read_id(root)
    if made is None:  # a link to nowhere holds the name
        raise damaged(path)
    return made


@contextlib.contextmanager
def refusing(path: Path) -> Generator[None]:
    try:
        yield
    except OSError as error:
        raise items.Failure(
            f"cannot read or write the orchestrator's ID, {path}: {error.strerror or error}; "
            "make it readable and writable, then run the command again"
        ) from None
