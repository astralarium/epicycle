"""The kit's hooks: their entries in a clone's git config, and the rules of the push."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from . import config
from . import layout
from . import privacy
from .git import Failure
from .git import default_branch
from .git import git
from .git import read_git
from .git import run_git

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

INSTALL = "pipx install epicycle"
EVENTS = ("pre-commit", "pre-push")
ZERO = re.compile(r"0+")


def is_ancestor(old: str, new: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", old, new],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )


def push_refusals(remote: str, refs: str, default: Callable[[], str | None]) -> list[str]:
    """A reason per refused line of pre-push's stdin.
    Every ref under refs/heads/task/ is refused: task branches stay local.
    default returns the remote's default branch; called only for a push naming a branch.
    An unreadable default branch leaves none protected: the first push to an empty remote passes."""
    lines = [line for line in refs.splitlines() if line.split()]
    branches = any(
        len(line.split()) == 4 and line.split()[2].startswith("refs/heads/") for line in lines
    )
    protected = default() if branches else None
    out = []
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            out.append(f"cannot read pre-push input: {line}")
            continue
        local_ref, local_sha, remote_ref, remote_sha = fields
        if protected is not None and remote_ref == f"refs/heads/{protected}":
            out.append(
                f"refusing an update of {protected} on {remote}: it is the remote's default branch; "
                f"the user's override is `git push --no-verify`"
            )
        elif remote_ref.startswith("refs/heads/task/"):
            out.append(
                f"refusing {remote_ref} on {remote}: task branches stay local; run "
                "`epc task finish`"
            )
        elif ZERO.fullmatch(local_sha):
            out.append(f"refusing to delete {remote_ref} on {remote}")
        elif not ZERO.fullmatch(remote_sha) and not is_ancestor(remote_sha, local_sha):
            out.append(f"refusing a non-fast-forward update of {remote_ref} on {remote}")
    return out


def ref_texts(root: str | Path, refs: str) -> Iterator[tuple[str, str]]:
    """(ref, text) of each line of refs, pre-push's stdin: a new ref's name,
    and an annotated tag's message."""
    for _, sha, ref, held in filter(None, map(str.split, refs.splitlines())):
        text = ref if ZERO.fullmatch(held) else ""
        if ref.startswith("refs/tags/") and git("cat-file", "-t", sha, cwd=root) == "tag":
            # A message can be in another encoding than UTF-8.
            tag = run_git(["cat-file", "tag", sha], root, errors="replace").stdout
            text += "\n" + tag.partition("\n\n")[2]
        yield ref, text


def pre_push(args: list[str], refs: str) -> int:
    """Reads no field of the checkout's epicycle.json, so a broken one leaves the push judged."""
    root = config.checkout_root()
    remote = args[0] if args else "the remote"
    url = args[1] if len(args) > 1 else None
    refusals = push_refusals(remote, refs, lambda: default_branch(remote, url))
    if not refusals:
        tips = [f[1] for f in map(str.split, refs.splitlines()) if f and not ZERO.fullmatch(f[1])]
        refusals = privacy.refusals(
            root,
            tips,
            "rewrite that commit of your branch without the term, a later commit does not drop it; "
            "a branch or tag takes another name or message",
            "then push again; the user's override is `git push --no-verify`",
            named=ref_texts(root, refs),
        )
    for reason in refusals:
        print(f"pre-push: {reason}", file=sys.stderr)
    return 1 if refusals else 0


def section(event: str) -> str:
    return f"hook.epc-{event}"


def entry(event: str) -> list[tuple[str, str]]:
    """The (key, value) lines of event's section.
    The command comes first: git refuses a commit on an event without a command."""
    return [
        (f"{section(event)}.command", f"[ ! -f {layout.CONFIG} ] || epc hook {event}"),
        (f"{section(event)}.event", event),
    ]


class Setting(NamedTuple):
    # The config file that holds it; None for git's command line and GIT_CONFIG variables.
    file: Path | None
    key: str
    # None for a key without a value, which git reads as true.
    value: str | None


def own_config(root: str | Path) -> Path:
    return (Path(root) / git("rev-parse", "--git-common-dir", cwd=root) / "config").resolve()


def settings(root: str | Path) -> list[Setting]:
    """What git reads in root, of every scope, that acts on the kit's hooks."""
    names = "|".join(EVENTS)
    pattern = rf"^hook\.(epc-({names})\..*|({names})\.enabled)$"
    run = run_git(["config", "--show-origin", "-z", "--get-regexp", pattern], root)
    if run.returncode not in (0, 1):
        raise Failure(f"cannot read the git config of {root}: {run.stderr.strip()}")
    fields = run.stdout.split("\0")
    out = []
    for origin, line in zip(fields[::2], fields[1::2]):
        key, separator, value = line.partition("\n")
        kind, _, path = origin.partition(":")
        file = (Path(root) / path).resolve() if kind == "file" else None
        out.append(Setting(file, key, value if separator else None))
    return out


def held_entry(found: list[Setting], file: Path, event: str) -> list[tuple[str, str | None]]:
    prefix = f"{section(event)}."
    return [(s.key, s.value) for s in found if s.file == file and s.key.startswith(prefix)]


def write_entries(root: str | Path) -> None:
    """Puts the kit's hooks in the config of the clone at root, which its worktrees share.
    A section that differs is written again whole; an equal one stays as it is."""
    found, file = settings(root), own_config(root)
    for event in EVENTS:
        held = held_entry(found, file, event)
        if held == entry(event):
            continue
        if held:
            git("config", "--local", "--remove-section", section(event), cwd=root)
        for key, value in entry(event):
            git("config", "--local", key, value, cwd=root)


def problems(root: str | Path) -> list[str]:
    """What keeps the kit's hooks from running as written in the clone whose primary is root.
    Any other setting of theirs outside the clone's own config counts,
    since git joins all scopes."""
    try:
        found, file = settings(root), own_config(root)
        joined = found[:]
        # git reads a worktree's own config only under this extension.
        extended = ("config", "--type=bool", "extensions.worktreeConfig")
        if read_git(*extended, cwd=root) == "true":
            for worktree in filter(Path.is_dir, layout.linked_worktrees(root)):
                joined += settings(worktree)
    except Failure as error:
        return [str(error)]
    out = []
    for event in EVENTS:
        held = held_entry(found, file, event)
        if held != entry(event):
            state = "differs from the kit's" if held else "is missing"
            out.append(f"the git config section {section(event)} {state}; run `epc sync`")
    kits = [line for event in EVENTS for line in entry(event)]
    for setting in joined:
        if setting.key.startswith("hook.epc-"):
            if setting.file == file or (setting.key, setting.value) in kits:
                continue
        elif setting.value is None or setting.value.lower() not in ("false", "no", "off", "0", ""):
            continue
        out.append(
            f"{setting.file} sets {setting.key}, which overrides the kit's hook; remove it there"
            if setting.file
            else f"a GIT_CONFIG variable sets {setting.key}, which overrides the kit's hook; unset it"
        )
    return list(dict.fromkeys(out))
