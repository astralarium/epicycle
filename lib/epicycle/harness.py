"""The workspace root as the agent harness: the files a session opened at the workspace loads."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

from . import body
from . import config
from . import environment
from . import hooks
from . import launcher
from . import layout
from . import lock

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Container
    from collections.abc import Generator
    from collections.abc import Iterator
    from contextlib import AbstractContextManager
    from typing import Any

# The rules of every agent, which a workspace's AGENTS.md has in full.
RULES = "lib/epicycle/rules.md"
MARKER = "<!-- epicycle:workspace -->"
AGENTS_MD = "AGENTS.md"
CLAUDE_MD = "CLAUDE.md"
# An HTML comment, closed or not.
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
# How the kit's guard hook opens in each release.
GUARD_START = 'command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; '
# The guard hook: `epc guard`; exit 2 blocks the command. It also holds while `epc` is upgraded.
GUARD = f'{GUARD_START}install it: {hooks.INSTALL}" >&2; exit 2; }}; epc guard || exit 2'


def user_only(command: str) -> None:
    """Refuses command in an agent's session."""
    if environment.agent_session():
        raise Failure(f"ask the user to run `{command}`")


CLAUDE_SETTINGS = ".claude/settings.json"
# The user's own settings for the workspace, which epc does not write.
LOCAL_SETTINGS = ".claude/settings.local.json"
# Claude Code's switch for every hook.
HOOKS_OFF = "disableAllHooks"
# The way to the hooks in a cloud session.
SETUP_SCRIPT = (
    "ask the user to put `epc agent settings > ~/.claude/settings.json` "
    "in the environment's setup script and to start a new session"
)
# What a cloud session without the hooks is told.
NO_HOOKS = f"the kit's hooks do not run in this session; {SETUP_SCRIPT}"
# The SessionStart hook: gives a Claude session the exports of `epc agent env`.
ENV_HOOK = 'epc agent env >> "$CLAUDE_ENV_FILE"'
# The SessionStart hook of the matcher compact: its output joins the compacted session's context.
COMPACT_HOOK = "epc agent compacted"
COMPACTED = (
    "The session was compacted. A skill's text above may be an old copy: "
    "load it again before you use it. "
    "Put on the host what others need and only your summary has, unless it must not be public. "
    "If you orchestrate, then run `epc next`."
)
# The PreCompact hook: its output joins the instructions for a compaction's summary.
# `|| true`: exit 2 blocks the compaction, and a release without the command exits 2.
COMPACTING_HOOK = "epc agent compacting || true"
COMPACTING = (
    "Leave out rules that are in AGENTS.md, a skill or an issue: the session reads them again. "
    "Keep the user's decisions that are recorded nowhere else, what is in progress, "
    "the next step, and what must not be public."
)
# What the harness leads to: the workspace's copy of a release of the kit, or a link to a checkout.
KIT_COPY = f"{layout.LOCAL}/kit"
# The parts of the kit that the copy has.
COPIED = ("skills", "agents", "lib")
# The kit's agents whose effort the workspace sets, <name>.md each.
OWN_AGENTS = f"{layout.LOCAL}/agents"
# The file of the copy that names its release, or NO_RELEASE for a kit that is none.
RELEASE = "release"
# The folders that replace writes in, beside a folder; one older than an hour lost its process.
PLACING = ".placing-"
PLACING_SECONDS = 3600
BYTECODE = "__pycache__"
GH_SHIM = f"{layout.SHIMS}/gh"
GH_SHIM_TEXT = f"""#!/usr/bin/env python3
# Written by epc: runs the next gh on PATH with the token of the agents' login for the command.
import sys

if not getattr(sys.flags, "safe_path", False):
    del sys.path[0]  # this folder: no module beside the shim is imported
from pathlib import Path  # noqa: E402

sys.dont_write_bytecode = True
lib = Path(__file__).resolve().parent.parent.parent / "{KIT_COPY}/lib"
# Without __init__.py, Python would take another package of this name.
if not all((lib / "epicycle" / name).is_file() for name in ("__init__.py", "shim.py")):
    print("epc: the gh shim cannot find the kit's code in %s; run `epc sync`" % lib, file=sys.stderr)
    sys.exit(1)
sys.path.insert(0, str(lib))
from epicycle import python_refusal  # noqa: E402

refusal = python_refusal()
if refusal:
    print(refusal, file=sys.stderr)
    sys.exit(1)
from epicycle import shim  # noqa: E402

sys.exit(shim.gh(sys.argv[1:], __file__))
"""
# Required Claude permissions: ask before edits to .epicycle/, the workspace's AGENTS.md and
# CLAUDE.md, which hold the rules, and the agent settings. An Edit rule covers every edit tool.
# And before the commands that add a repo, whose setup, hooks and agent instructions run here.
ASK = (
    *(
        f"Edit({path})"
        for path in (
            "/.epicycle/**",
            f"/{AGENTS_MD}",
            f"/{CLAUDE_MD}",
            f"/{CLAUDE_SETTINGS}",
            f"/{LOCAL_SETTINGS}",
        )
    ),
    "Bash(epc clone:*)",
    "Bash(epc convert:*)",
    "Bash(epc repo add:*)",
)
# The entries of permissions that an earlier epc wrote and this one does not.
FORMER_ASK = tuple(
    f"{tool}({path})"
    for tool in ("Edit", "Write")
    for path in (
        "/.epicycle/**",
        "/epicycle.json",
        "/**/epicycle.json",
        f"/{CLAUDE_SETTINGS}",
        f"/{LOCAL_SETTINGS}",
        "/.claude/shims/gh",
        "/.codex/hooks.json",
    )
)
FORMER_DENY = ("Bash(git commit --no-verify:*)", "Bash(git commit -n:*)")
# Link folder -> (kit folder, suffix of an entry).
LINKS = {
    ".claude/skills": ("skills", ""),
    ".claude/agents": ("agents", ".md"),
}
IGNORES = (".ignore", ".gitignore")
IGNORED = ".tasks/"
# The folder of conventions notes, <repo>.md each: what deliver learned of a repo without
# epicycle.json beyond its own AGENTS.md or CLAUDE.md.
CONVENTIONS_NOTES = ".notes/conventions"


class Failure(config.ConfigError):
    """The message is the user-facing reason; the command exits 1."""


class Refused(Failure):
    """The parts of the harness that were not written, once all else is; refused: why, each."""

    def __init__(self, refused: list[str]) -> None:
        super().__init__("; ".join(refused))
        self.refused = refused


def conventions_note(workspace: layout.Workspace, repo: str) -> Path:
    return Path(workspace.root) / CONVENTIONS_NOTES / f"{repo}.md"


def compacted() -> int:
    print(COMPACTED)
    return 0


def compacting() -> int:
    print(COMPACTING)
    return 0


def one_file(folder: Path) -> bool:
    """Whether a link makes folder's CLAUDE.md and AGENTS.md one file."""
    return (folder / CLAUDE_MD).resolve() == (folder / AGENTS_MD).resolve()


def newline_of(lines: list[str]) -> str:
    return "\r\n" if lines and lines[0].endswith("\r\n") else "\n"


def read_lines(path: Path) -> list[str]:
    """The lines of path, each with its newline as written; none for a missing file."""
    try:
        with open(path, encoding="utf-8", newline="") as file:
            return file.readlines()
    except FileNotFoundError:
        return []
    except OSError as error:
        raise Failure(f"cannot read {path}: {error.strerror or error}") from None
    except UnicodeDecodeError as error:
        raise Failure(
            f"{path.name} is not valid UTF-8 ({error.reason} at byte {error.start})"
        ) from None


def guides(primary: Path) -> list[Path]:
    """The CLAUDE.md and AGENTS.md of the checkout primary, one where a link makes them one file;
    its AGENTS.md where it has neither."""
    found = [path for path in (primary / CLAUDE_MD, primary / AGENTS_MD) if path.is_file()]
    if len(found) == 2 and one_file(primary):
        return found[:1]
    return found or [primary / AGENTS_MD]


# (event, matcher, fields) of each hook of the kit; the guard reads Bash payloads alone.
# onFailure: a guard that fails or runs longer than timeout, in seconds, blocks the command.
HOOKS = (
    ("PreToolUse", "Bash", {"command": GUARD, "timeout": 60, "onFailure": "block"}),
    ("SessionStart", None, {"command": ENV_HOOK}),
    ("SessionStart", "compact", {"command": COMPACT_HOOK}),
    ("PreCompact", None, {"command": COMPACTING_HOOK}),
)


# Each command that an epc wrote as the guard's hook without a time limit.
FORMER_GUARDS = (
    GUARD,
    "epc guard",
    '"$CLAUDE_PROJECT_DIR"/.epicycle/bin/guard-git-command',
    f'{GUARD_START}install it: pipx install epicycle" >&2; exit 2; }}; exec epc guard',
    rf'{GUARD_START}run \`pipx install epicycle\`" >&2; exit 2; }}; exec epc guard',
)
# The globs of the instructions in all task worktrees:
# the workspace imports those of the primary checkouts.
EXCLUDES = tuple(f"**/{layout.TASKS}/*/*/*/*/{name}" for name in (CLAUDE_MD, AGENTS_MD))
# Claude Code's setting that keeps its own lines out of commits and PRs.
NO_ATTRIBUTION = {"commit": "", "pr": "", "sessionUrl": False}


def hook_settings() -> dict[str, list[object]]:
    """The hooks of Claude's settings, by event."""
    events: dict[str, list[object]] = {}
    for event, matcher, fields in HOOKS:
        entry = {"matcher": matcher} if matcher else {}
        events.setdefault(event, []).append({**entry, "hooks": [{"type": "command", **fields}]})
    return events


def wanted_settings() -> dict[str, Any]:
    """The whole of a workspace's .claude/settings.json."""
    return {
        "hooks": hook_settings(),
        "permissions": {"ask": list(ASK)},
        "sandbox": {"filesystem": {"allowWrite": [str(lock_folder())]}},
        "claudeMdExcludes": list(EXCLUDES),
    }


def user_settings() -> int:
    """Prints the text of ~/.claude/settings.json for a cloud session,
    which starts before its workspace is there and so runs no hook of the workspace's settings."""
    print(json_text({"attribution": NO_ATTRIBUTION, "hooks": hook_settings()}, None), end="")
    return 0


def kits_hook(event: str, matcher: object, hook: object) -> bool:
    """Whether an epc wrote hook, of the event under matcher, exactly so."""
    now = [(e, m, {"type": "command", **fields}) for e, m, fields in HOOKS]
    former = [("PreToolUse", "Bash", {"type": "command", "command": c}) for c in FORMER_GUARDS]
    return (event, matcher, hook) in now + former


def shown(entry: object) -> str:
    """entry of a settings file, on one line."""
    if isinstance(entry, str) and entry.isprintable():
        return entry
    return json.dumps(entry, ensure_ascii=False)


def others_hooks(event: str, entry: object) -> list[str]:
    """What of entry, of the hooks of the event, no epc wrote."""
    if not (
        isinstance(entry, dict)
        and entry.keys() <= {"matcher", "hooks"}
        and isinstance(held := entry.get("hooks"), list)
    ):
        return [shown(entry)]
    found = []
    for hook in held:
        if kits_hook(event, entry.get("matcher"), hook):
            continue
        command = hook.get("command") if isinstance(hook, dict) else None
        ours = (ENV_HOOK, COMPACT_HOOK, COMPACTING_HOOK, *FORMER_GUARDS)
        # A command of epc's own tells nothing of what was changed.
        if isinstance(command, str) and command not in ours:
            found.append(shown(command))
        else:
            found.append(shown({**entry, "hooks": [hook]}))
    return found


def epcs_exclude(glob: object, repos: Collection[str]) -> bool:
    """Whether an epc wrote glob into claudeMdExcludes of a workspace of repos, wherever it was."""
    if glob in EXCLUDES:
        return True
    ends = [rf"{re.escape(layout.TASKS)}/\*/\*/\*/[^/]+/({CLAUDE_MD}|{AGENTS_MD})"]
    ends += [f"{layout.PRIMARY}/{re.escape(repo)}/{CLAUDE_MD}" for repo in repos]
    return (
        isinstance(glob, str)
        and os.path.isabs(glob)
        and re.search(rf"/({'|'.join(ends)})\Z", glob) is not None
    )


def epcs_entries(repos: Collection[str]) -> dict[str, Any]:
    """What an epc wrote into the settings of a workspace of repos: the keys of each object,
    and for each list a function that names what of an entry no epc wrote."""

    def among(test: Callable[[object], object]) -> Callable[[object], list[str]]:
        return lambda entry: [] if test(entry) else [shown(entry)]

    def lock_path(entry: object) -> bool:
        return isinstance(entry, str) and os.path.isabs(entry) and Path(entry).name == "lock"

    events = dict.fromkeys(event for event, _, _ in HOOKS)
    return {
        "hooks": {event: partial(others_hooks, event) for event in events},
        "permissions": {
            "ask": among(lambda entry: entry in (*ASK, *FORMER_ASK)),
            "deny": among(lambda entry: entry in FORMER_DENY),
        },
        "sandbox": {"filesystem": {"allowWrite": among(lock_path)}},
        "claudeMdExcludes": among(lambda entry: epcs_exclude(entry, repos)),
    }


def others(
    value: object, epcs: dict[str, Any] | Callable[[object], list[str]] | None, key: str = ""
) -> list[str]:
    """Each entry or dotted key of value, at key of the settings, that no epc wrote,
    where epcs is what epcs_entries gives for that key."""
    if isinstance(epcs, dict) and isinstance(value, dict):
        return [
            found
            for name, inner in value.items()
            for found in others(inner, epcs.get(name), f"{key}.{name}" if key else name)
        ]
    if isinstance(value, list) and epcs is not None and not isinstance(epcs, dict):
        return [found for entry in value for found in epcs(entry)]
    return [key]


def settings_faults(root: Path) -> tuple[str | None, dict[Path, str]]:
    """(the line on the file that turns off every hook in the workspace at root, else None;
    {each settings file that cannot be read: its line}).
    Claude Code skips a file it cannot read; of the others,
    the first in its order that states HOOKS_OFF decides."""
    user = environment.CLAUDE_CONFIG_DIR.read() or os.path.join(os.path.expanduser("~"), ".claude")
    stated: list[tuple[Path, object]] = []
    unread = {}
    for path in (root / LOCAL_SETTINGS, root / CLAUDE_SETTINGS, Path(user) / "settings.json"):
        try:
            held = read_json(path)[1]
        except Failure as error:
            # The harness refuses a link in place of the workspace's settings, whatever it holds.
            if path != root / CLAUDE_SETTINGS or not os.path.islink(path):
                unread[path] = f"{error}; fix the file"
            continue
        if HOOKS_OFF in held:
            stated.append((path, held[HOOKS_OFF]))
    off = None
    if stated and stated[0][1] is True:
        off = f"{stated[0][0]} sets {HOOKS_OFF} to true; delete the key there"
    return off, unread


def unhooked() -> bool:
    """Whether an agent runs this in a session whose start hook did not run."""
    # The start hook sets EPICYCLE_AGENT.
    return environment.session_harness() is not None and not environment.AGENT.read().strip()


def unhooked_line(root: Path) -> str | None:
    """What to tell an agent's session whose start hook did not run; None in any other session."""
    if not unhooked():
        return None
    started = "this session's start hook did not run:"
    cloud = environment.REMOTE_SESSION.read()
    way_on = SETUP_SCRIPT if cloud else f"ask the user to open a new session in {root}"
    off, unread = settings_faults(root)
    # The kit's hooks are in the workspace's settings; another broken file stops none of them.
    shared = root / CLAUDE_SETTINGS
    if cause := off or (f"{shared} cannot be read; fix the file" if shared in unread else None):
        return f"{started} {cause}, then {way_on}"
    unseen = "neither managed settings nor `--settings` turns the hooks off"
    if cloud:
        return f"{NO_HOOKS}; if the hooks still do not run, ask them to check that {unseen}"
    return (
        f"{started} {way_on}; "
        "if that session shows this line too, ask them to check that `epc` is on the "
        "`PATH` of the program that starts it, that it loads the project's settings "
        f"and that {unseen}"
    )


def differing_keys(held: dict[str, Any], wanted: dict[str, Any]) -> list[str]:
    """The dotted name of each key that held and wanted do not both have with one value."""
    found = []
    for key in {**wanted, **held}:
        value, inner = wanted.get(key), held.get(key)
        if isinstance(value, dict):
            below = differing_keys(inner if isinstance(inner, dict) else {}, value)
            found += [f"{key}.{name}" for name in below]
        elif key not in held or key not in wanted or inner != value:
            found.append(key)
    return found


def lock_folder() -> Path:
    return lock.lock_paths()[0]


def json_text(data: object, before: str | None) -> str:
    indent = re.search(r"\n([ \t]+)\S", before or "")
    return json.dumps(data, indent=indent.group(1) if indent else 2, ensure_ascii=False) + "\n"


def read_json(path: Path) -> tuple[str, dict[str, Any]]:
    """(text, JSON object) of the file at path; ("", {}) if it is missing."""
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except (FileNotFoundError, NotADirectoryError):
        return "", {}
    except OSError as error:
        raise Failure(f"cannot read {path}: {error.strerror or error}")
    except ValueError as error:
        raise Failure(f"{path} is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise Failure(f"{path} must be a JSON object")
    return text, data


def contents(folder: Path, *parts: str) -> dict[str, tuple[bytes, bool] | None]:
    """{path in folder: (bytes, whether executable)} of each file in parts of folder,
    Python's bytecode aside; None for a link, an empty folder and what cannot be read."""
    found: dict[str, tuple[bytes, bool] | None] = {}
    for path in [path for part in parts for path in (folder / part, *(folder / part).rglob("*"))]:
        rel = path.relative_to(folder).as_posix()
        try:
            if path.is_symlink():
                found[rel] = None
            elif path.is_dir():
                if path.name != BYTECODE and not any(path.iterdir()):
                    found[rel] = None
            elif path.exists() and (path.parent.name != BYTECODE or path.suffix != ".pyc"):
                found[rel] = (path.read_bytes(), os.access(path, os.X_OK))
        except OSError:
            found[rel] = None
    return found


def differing(copy: Path, wanted: dict[str, tuple[bytes, bool]]) -> list[str] | None:
    """The paths where copy differs from wanted; None where copy is no folder.
    An executable bit that wanted lacks is no difference: some file systems set each."""
    if copy.is_symlink() or not copy.is_dir():
        return None
    held = contents(copy, "")

    def same(path: str) -> bool:
        want, have = wanted.get(path), held.get(path)
        return bool(want and have and want[0] == have[0] and have[1] >= want[1])

    return sorted(path for path in {*wanted, *held} if not same(path))


def compile_library(tree: Path) -> None:
    """Writes checked-hash bytecode of tree's lib/ for PATH's python3, which runs tree's scripts.
    Silent: a missing python3 or a failing compile costs a compile at each run."""
    python = shutil.which("python3")
    if not python:
        return
    command = [python, "-I", "-m", "compileall", "-q", "--invalidation-mode", "checked-hash"]
    with contextlib.suppress(OSError):
        subprocess.run([*command, str(tree / "lib")], capture_output=True)


@contextlib.contextmanager
def beside(folder: Path) -> Generator[Path]:
    """A temporary folder beside folder, for what is renamed into its place or out of it.
    Deletes those that a lost process left."""
    folder.parent.mkdir(parents=True, exist_ok=True)
    for left in folder.parent.glob(f"{PLACING}*"):
        with contextlib.suppress(FileNotFoundError):
            if left.stat().st_mtime < time.time() - PLACING_SECONDS:
                shutil.rmtree(left, ignore_errors=True)
    with tempfile.TemporaryDirectory(
        dir=folder.parent, prefix=PLACING, ignore_cleanup_errors=True
    ) as made:
        yield Path(made)


def replace(folder: Path, write: Callable[[Path], None], placed: Callable[[], bool]) -> None:
    """Has write make folder, or a link, anew at a path beside it, then renames that into place.
    What was there goes, of a link the link alone,
    unless placed says that another process has put what is wanted there meanwhile."""
    try:
        with beside(folder) as aside:
            made = aside / "made"
            write(made)
            for last in (False, True):
                try:
                    os.rename(made, folder)
                    break
                except OSError:
                    if placed():
                        break
                    if last:
                        raise
                with contextlib.suppress(FileNotFoundError):
                    os.rename(folder, aside / "former")
    except OSError as error:
        # Not the temporary folder, which is gone.
        if PLACING in str(error.filename2 or error.filename):
            error.filename, error.filename2 = str(folder), None
        raise


def with_effort(text: str, effort: str) -> str:
    """The text of an agent's file with that effort in its front matter."""
    front, end, rest = text.partition("\n---\n")
    front = re.sub(r"\neffort:.*", "", front)
    return f"{front}\neffort: {effort}{end}{rest}"


class Harness:
    """The harness of the workspace, by the running kit.

    source   the running kit; for a linked worktree of a repo of the workspace its primary checkout,
             so that each checkout writes the same harness
    dry      writes nothing; stale names each piece a write would change
    changed  the paths written or removed, relative to root
    stale    each piece missing or differing, with how
    notes    each entry left out, with why
    refused  why a part could not be written
    """

    def __init__(self, workspace: layout.Workspace, dry: bool = False) -> None:
        self.workspace, self.dry = workspace, dry
        self.source = layout.primary_of(workspace, launcher.KIT)
        self.root = Path(workspace.root)
        self.changed, self.stale, self.notes, self.refused = [], [], [], []

    def remove(self, path: Path) -> None:
        rel = self.rel(path)
        if self.dry:
            self.stale.append(f"{rel} is no longer needed")
        else:
            path.unlink()
        self.changed.append(rel)

    def link(self, path: Path, value: str | Path) -> None:
        rel = self.rel(path)
        if self.dry:
            if path.is_symlink():
                self.stale.append(f"{rel} links to {os.readlink(path)}, not to {value}")
            elif path.exists():
                self.stale.append(f"{rel} is not a link to {value}")
            else:
                self.stale.append(f"{rel} is missing")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(value, path)
        self.changed.append(rel)

    def primaries(self) -> Iterator[tuple[str, Path]]:
        for repo in self.workspace.repos:
            primary = layout.path(self.workspace, repo)
            if (primary / ".git").exists():
                yield repo, primary

    def rel(self, path: str | Path) -> str:
        return Path(os.path.relpath(path, self.root)).as_posix()

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def writable(self, path: Path) -> bool:
        """Whether neither path nor a folder above it up to the root is a link;
        notes the first link found."""
        for at in [path, *path.parents]:
            if at == self.root:
                return True
            if at.is_symlink():
                self.note(f"{self.rel(at)} is a link; epc leaves it as it is")
                return False
        return True

    def write_file(self, path: Path, text: str, executable: bool = False) -> None:
        if not self.writable(path):
            return
        same = path.is_file() and path.read_bytes() == text.encode()
        if same and (not executable or os.access(path, os.X_OK)):
            return
        if self.dry:
            state = (
                "is not executable"
                if same
                else "differs from what epc writes"
                if path.is_file()
                else "is missing"
            )
            self.stale.append(f"{self.rel(path)} {state}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            if same:
                path.chmod(0o755)
            else:
                try:
                    layout.write_whole(path, text, 0o755 if executable else None)
                except OSError as error:
                    # Not the temporary file that write_whole names.
                    error.filename, error.filename2 = str(path), None
                    raise
        self.changed.append(self.rel(path))

    def owned(self, link: Path, rel: str, key: str) -> bool:
        """Whether link, an entry of the harness folder rel, is one the harness writes:
        a link to OWN_AGENTS/<name>,
        to the entry key/<name> of KIT_COPY,
        or to rel/<name> of a folder of main/, whether or not the workspace lists its repo."""
        if not link.is_symlink():
            return False
        parts, name = Path(self.rel(link.parent / os.readlink(link))).parts, link.name
        if parts[:1] == (layout.PRIMARY,):
            return parts[2:] == (*rel.split("/"), name)
        return parts in ((*Path(KIT_COPY).parts, key, name), (*Path(OWN_AGENTS).parts, name))

    def taken(self, folder: Path) -> str | None:
        """What stands in place of folder or of the one above it, below the root."""
        for at in (folder.parent, folder):
            if at != self.root and (at.is_symlink() or (at.exists() and not at.is_dir())):
                return f"{self.rel(at)} is a {'link' if at.is_symlink() else 'file'}"
        return None

    def real_folder(self, folder: Path) -> None:
        if said := self.taken(folder):
            raise Failure(f"{said}; put a folder in its place")

    def folder(self, rel: str) -> Path | None:
        """The harness folder rel; None where a link or file holds its place or one above it."""
        folder = self.root / rel
        if said := self.taken(folder):
            # The settings part refuses what stands in place of .claude.
            if not self.taken(folder.parent):
                self.note(f"{said}; epc writes nothing there")
            return None
        return folder

    def kit_names(self, key: str, suffix: str) -> list[str]:
        folder = self.source / key
        if not folder.is_dir():
            return []
        if key == "skills":
            return sorted(f.name for f in folder.iterdir() if (f / "SKILL.md").is_file())
        return sorted(f.name for f in folder.iterdir() if f.suffix == suffix and f.is_file())

    def repo_entries(self, rel: str, wanted: dict[str, str], kit: Container[str]) -> None:
        """Adds to wanted a link to each entry of a repo, in its primary's folder rel,
        leaving out a name two repos share and a name kit takes."""
        found = {}
        for repo, primary in self.primaries():
            folder = primary / rel
            if folder.is_dir() and not folder.is_symlink():
                for entry in sorted(folder.iterdir()):
                    found.setdefault(entry.name, []).append((repo, entry))
        for name, holders in sorted(found.items()):
            if len(holders) > 1:
                # Each repo's agents read their own verify skill.
                if name == "verify":
                    continue
                self.notes.append(
                    f"left out {rel}/{name}, since more than one repo has it: "
                    f"{', '.join(r for r, _ in holders)}"
                )
            elif name in kit:
                self.notes.append(
                    f"left out {rel}/{name} of the repo {holders[0][0]}: the kit has one of that name"
                )
            else:
                wanted[name] = self.rel(holders[0][1])

    def place(self, rel: str, key: str, wanted: dict[str, str]) -> None:
        """Makes the folder rel hold wanted, name -> link target relative to the root.
        Removes the harness's other links and keeps the user's entries.
        key is the kit tree's folder of the link folder."""
        folder = self.folder(rel)
        if folder is None:
            return
        wanted = {name: os.path.relpath(self.root / to, folder) for name, to in wanted.items()}
        replaced = set()  # a dry run's links pointing elsewhere
        if folder.is_dir():
            for entry in sorted(folder.iterdir()):
                if self.owned(entry, rel, key) and wanted.get(entry.name) != os.readlink(entry):
                    if self.dry and entry.name in wanted:
                        replaced.add(entry.name)
                    else:
                        self.remove(entry)
        for name, value in sorted(wanted.items()):
            path = folder / name
            if path.is_symlink() and os.readlink(path) == value:
                continue
            if (path.exists() or path.is_symlink()) and name not in replaced:
                self.note(f"{rel}/{name} is the workspace's own; epc keeps it")
                continue
            self.link(path, value)

    def whole(self, rel: str, wanted: dict[str, tuple[bytes, bool]]) -> None:
        """Replaces the folder rel whole where it differs from wanted, as contents gives it,
        and removes it where wanted is empty."""
        copy = self.root / rel
        there = os.path.lexists(copy)
        paths = differing(copy, wanted)
        if paths == [] if wanted else not there:
            return
        self.changed.append(rel)
        if self.dry:
            state = "is no longer needed"
            if wanted:
                state = "is a link or a file, not a folder" if there else "is missing"
            if wanted and paths:
                more = f" and {len(paths) - 3} more" if len(paths) > 3 else ""
                state = f"differs from what epc writes in {', '.join(paths[:3])}{more}"
            self.stale.append(f"{rel} {state}")
            return

        def write(target: Path) -> None:
            for name, (data, executable) in wanted.items():
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                if executable:
                    path.chmod(0o755)
            if (target / "lib").is_dir():
                compile_library(target)

        try:
            if wanted:
                replace(copy, write, lambda: differing(copy, wanted) == [])
            else:
                with beside(copy) as aside:
                    os.rename(copy, aside / "former")
        except OSError as error:
            raise Failure(f"cannot replace {copy}: {error}") from None

    def copied(self) -> dict[str, tuple[bytes, bool]]:
        """The contents that KIT_COPY gets."""
        found = {}
        for path, held in contents(self.source, *COPIED).items():
            if held:
                found[path] = held
            elif not (self.source / path).is_dir():
                raise Failure(f"{self.source / path} is a link or cannot be read")
        release = launcher.own_release() or launcher.NO_RELEASE
        return {**found, RELEASE: (f"{release}\n".encode(), False)}

    def kit(self) -> None:
        """Makes KIT_COPY a copy of the kit where that is installed, a link to a checkout."""
        if launcher.installed_version() is not None:
            self.whole(KIT_COPY, self.copied())
            return
        path, value = self.root / KIT_COPY, str(self.source)

        def placed() -> bool:
            return path.is_symlink() and os.readlink(path) == value

        if placed():
            return
        if self.dry:
            self.link(path, value)
        else:
            replace(path, lambda made: made.symlink_to(value), placed)
            self.changed.append(KIT_COPY)

    def links(self) -> None:
        efforts = config.agent_efforts("claude", self.root)
        for rel, (key, suffix) in LINKS.items():
            kit = {name: f"{KIT_COPY}/{key}/{name}" for name in self.kit_names(key, suffix)}
            if key == "agents":
                if efforts is None:
                    continue
                own = {}
                for name in kit.keys() & efforts.keys():
                    text = (self.source / key / name).read_text(encoding="utf-8")
                    own[name] = (with_effort(text, efforts[name]).encode(), False)
                    kit[name] = f"{OWN_AGENTS}/{name}"
                self.whole(OWN_AGENTS, own)
            wanted = dict(kit)
            self.repo_entries(rel, wanted, kit)
            self.place(rel, key, wanted)

    def block_text(self) -> str:
        """The rules, then the imports of each repo's instructions,
        and of the conventions note, present or not, of each repo without epicycle.json."""
        rules = (self.source / RULES).read_text(encoding="utf-8").rstrip("\n")
        imports, notes = [], []
        for repo in self.workspace.repos:
            primary = layout.path(self.workspace, repo)
            imports += guides(primary)
            if not (primary / layout.CONFIG).is_file():
                notes.append(conventions_note(self.workspace, repo))
        lines = [f"@{self.rel(path)}" for path in imports + notes]
        return "\n\n".join([rules, *(["\n".join(lines)] if lines else [])])

    def agents_md(self) -> None:
        path = self.root / AGENTS_MD
        if path.is_symlink():
            raise Failure(f"the workspace's {AGENTS_MD} is a link; put a file in its place")
        lines = read_lines(self.root / AGENTS_MD)
        newline = newline_of(lines)
        found = [index for index, line in enumerate(lines) if line.rstrip() == MARKER]
        if len(found) not in (0, 2):
            lines_found = f"{len(found)} line{'s' if len(found) > 1 else ''}"
            raise Failure(
                f"the workspace's {AGENTS_MD} has {lines_found} `{MARKER}`, but needs two or none; "
                "put one before and one after the text that epc wrote and indent or delete any "
                "other, or delete that text and every such line"
            )
        text = self.block_text().split("\n")
        content = [newline, *(line + newline for line in text), newline]
        if found:
            lines[found[0] + 1 : found[1]] = content
        else:
            marker = MARKER + newline
            lines[:0] = [marker, *content, marker, *([newline] if lines else [])]
        self.write_file(path, "".join(lines))

    def claude_md(self) -> None:
        path = self.root / CLAUDE_MD
        if one_file(self.root):
            return
        if path.is_symlink():
            raise Failure(f"the workspace's {CLAUDE_MD} is a link; put a file in its place")
        lines = read_lines(self.root / CLAUDE_MD)
        line = f"@{AGENTS_MD}"
        # A line in a fence or a comment imports nothing.
        read = COMMENT.sub("-", "".join(lines[index] for index in body.unfenced(lines)))
        if all(other.rstrip() != line for other in read.split("\n")):
            newline = newline_of(lines)
            lines[:0] = [line + newline, *([newline] if lines else [])]
            self.write_file(path, "".join(lines))

    def gh_shim(self) -> None:
        """Raises where it cannot write the shim: without it, an agent's gh has the user's login."""
        path = self.root / GH_SHIM
        self.real_folder(path.parent)
        if path.is_symlink() or path.is_dir():
            kind = "link" if path.is_symlink() else "folder"
            raise Failure(f"{GH_SHIM} is a {kind}; delete it")
        self.write_file(path, GH_SHIM_TEXT, executable=True)

    def settings(self) -> None:
        path = self.root / CLAUDE_SETTINGS
        self.real_folder(path.parent)
        # Unlike is_symlink, raises nothing where the folder cannot be read: the read names that.
        if os.path.islink(path):
            raise Failure(f"{CLAUDE_SETTINGS} is a link; put a file in its place")
        try:
            text, held = read_json(path)
            # Of a key that is there twice, a write would keep one value alone.
            json.loads(text or "{}", object_pairs_hook=layout.unique_keys)
        except Failure as error:
            raise Failure(f"{error}; fix the file") from None
        except ValueError as error:
            raise Failure(f"{path} is not valid JSON: {error}; fix the file") from None
        if found := others(held, epcs_entries(self.workspace.repos)):
            raise Failure(
                f"{CLAUDE_SETTINGS} has entries that are not epc's: "
                f"{', '.join(f'`{entry}`' for entry in found)}; "
                f"move them to {LOCAL_SETTINGS} or delete them, then run `epc sync` again"
            )
        data = wanted_settings()
        keys = differing_keys(held, data)
        if self.dry and text and keys:
            self.stale.append(
                f"{CLAUDE_SETTINGS} differs from what epc writes in {', '.join(keys)}"
            )
        elif keys:
            self.write_file(path, json_text(data, text))
            if not self.dry:
                allowed = held.get("sandbox", {}).get("filesystem", {}).get("allowWrite", [])
                for entry in dict.fromkeys(allowed):
                    if entry not in data["sandbox"]["filesystem"]["allowWrite"]:
                        self.note(
                            f"removed {entry} from sandbox.filesystem.allowWrite "
                            f"in {CLAUDE_SETTINGS}"
                        )

    def lock_folder(self) -> None:
        folder = lock_folder()
        if not self.dry:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self.note(
                    f"cannot create the lock folder {folder}: {error.strerror or error}; run `mkdir -p {shlex.quote(str(folder))}`"
                )

    def ignores(self) -> None:
        for rel in IGNORES:
            path = self.root / rel
            if not self.writable(path):
                continue
            text = "".join(read_lines(path)) if path.is_file() else ""
            if any(
                line.strip() in (".tasks", ".tasks/", "/.tasks", "/.tasks/")
                for line in text.splitlines()
            ):
                continue
            self.write_file(
                path, text + ("\n" if text and not text.endswith("\n") else "") + IGNORED + "\n"
            )

    def write(self) -> Harness:
        for part in (
            # The shim and the guard's hook first: an error that no part expects leaves them.
            self.gh_shim,
            self.settings,
            self.lock_folder,
            self.kit,
            self.links,
            self.ignores,
            self.agents_md,
            self.claude_md,
        ):
            try:
                part()
            except (config.ConfigError, layout.LayoutError) as error:
                self.refused.append(str(error))
            except OSError as error:
                # A rename or a link names the path it makes second.
                path = error.filename2 or error.filename
                self.refused.append(f"{path}: {error.strerror or error}")
        return self


def alone(root: str | Path) -> AbstractContextManager[None]:
    """Keeps the machine's other commands off the config and the harness
    of the workspace at root until the block ends."""
    return lock.alone("workspace", str(Path(root).resolve()))


@contextlib.contextmanager
def alone_where_possible(root: str | Path) -> Generator[None]:
    """As alone, but where the cache folder takes no lock, the block runs without one,
    and a line says why: the harness is what allows a sandbox to write that folder."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(alone(root))
        except lock.Refusal as refusal:
            print(
                f"epc: cannot take the workspace's lock: {refusal}; going on without it",
                file=sys.stderr,
            )
        yield


def write(root: str | Path) -> Harness:
    """Writes the harness of the workspace at root, by the config it holds once its turn comes.
    The user's own entries stay, except in Claude's settings, which are epc's.
    Nothing is written through a link; a link in a file's place is reported,
    and one in place of the gh shim, the settings, AGENTS.md or CLAUDE.md is refused
    once all else is written.
    """
    root = Path(root).resolve()
    with alone_where_possible(root):
        workspace = config.load_workspace(root)
        done = Harness(workspace).write()
    for note in done.notes:
        print(f"epc: {note}")
    shown = {next((f for f in LINKS if rel.startswith(f"{f}/")), rel) for rel in done.changed}
    if shown:
        print(f"epc: wrote the harness at {done.root}: {', '.join(sorted(shown))}")
    if done.refused:
        raise Refused(done.refused)
    return done
