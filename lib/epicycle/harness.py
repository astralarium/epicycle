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
from pathlib import Path

from . import body
from . import config
from . import environment
from . import hooks
from . import launcher
from . import layout
from . import lock
from . import style
from .launcher import KIT

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Container
    from collections.abc import Generator
    from collections.abc import Iterator
    from contextlib import AbstractContextManager
    from typing import Any
    from typing import TypeVar

    T = TypeVar("T")

# The rules of every agent, which a workspace's AGENTS.md has in full.
RULES = "lib/epicycle/rules.md"
MARKER = "<!-- epicycle:workspace -->"
# An import, at the start of a line or after a blank. A line that is indented or quoted
# may be code, so it counts as none: a missed import loads a file twice,
# a wrong one leaves the agents without its rules.
IMPORT = re.compile(r"^(?:[^\s>].*[ \t])?@(?:\./)?AGENTS\.md(?!\S)", re.MULTILINE)
# A code span or an HTML comment, whose import Claude Code does not follow.
UNREAD = re.compile(r"(`+)[^\n]*?\1|<!--.*?(?:-->|\Z)", re.DOTALL)
AGENTS_MD = "AGENTS.md"
CLAUDE_MD = "CLAUDE.md"
# How the kit's guard hook opens in each release: `epc sync` finds a hook of another form by it.
GUARD_START = 'command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; '
# The guard hook: `epc guard`; exit 2 blocks the command. It also holds while `epc` is upgraded.
GUARD = f'{GUARD_START}install it: {hooks.INSTALL}" >&2; exit 2; }}; epc guard || exit 2'


def user_only(command: str) -> None:
    """Refuses command in an agent's session."""
    if environment.agent_session():
        raise Failure(f"ask the user to run `{command}` in a terminal outside the agent's session")


CLAUDE_SETTINGS = ".claude/settings.json"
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
# The workspace's copy of what the harness leads to in the kit, and those parts of the kit.
KIT_COPY = f"{layout.LOCAL}/kit"
COPIED = ("skills", "agents", "lib")
# The file of the copy that names its release, or NO_RELEASE for a kit that is none.
RELEASE = "release"
# The folders that replace writes in, beside a folder; one older than an hour lost its process.
PLACING = ".placing-"
PLACING_SECONDS = 3600
BYTECODE = "__pycache__"
GH_SHIM = ".claude/shims/gh"
# The gh shim loads epicycle.agent from the kit's lib, {lib}, relative to the workspace root.
GH_SHIM_TEXT = """#!/usr/bin/env python3
# Written by epc: runs the next gh on PATH with the token of the agents' login for the command.
import sys
from pathlib import Path

sys.dont_write_bytecode = True
lib = Path(__file__).resolve().parent.parent.parent / {lib!r}
# Else Python would take another package of this name.
if not (lib / "epicycle" / "__init__.py").is_file():
    print("epc: the gh shim cannot find the kit's code in %s; run `epc sync`" % lib, file=sys.stderr)
    sys.exit(1)
sys.path.insert(0, str(lib))
from epicycle import python_refusal  # noqa: E402

refusal = python_refusal()
if refusal:
    print(refusal, file=sys.stderr)
    sys.exit(1)
from epicycle import agent  # noqa: E402

sys.exit(agent.gh(sys.argv[1:], __file__))
"""
# Required Claude permissions: ask before edits to .epicycle/, the workspace's AGENTS.md and
# CLAUDE.md, which hold the rules, the kit config, each repo's config in every checkout,
# the agent settings and the gh shim. An Edit rule covers every edit tool.
# And before the command that adds a repo, whose setup, hooks and agent instructions run here.
ASK = (
    *(
        f"Edit({path})"
        for path in (
            "/.epicycle/**",
            f"/{AGENTS_MD}",
            f"/{CLAUDE_MD}",
            "/epicycle.json",
            "/**/epicycle.json",
            "/.claude/settings.json",
            "/.claude/settings.local.json",
            f"/{GH_SHIM}",
        )
    ),
    "Bash(epc repo add:*)",
)
# Link folder -> (kit folder, suffix of an entry).
LINKS = {
    ".claude/skills": ("skills", ""),
    ".claude/agents": ("agents", ".md"),
}
IGNORES = (".ignore", ".gitignore")
IGNORED = ".tasks/"
VSCODE_SETTINGS = ".vscode/settings.json"
# The depth below the workspace root of a feature worktree: <type>/<slug>/<repo>.
SCAN_DEPTH = 3
# The folder of conventions notes, <repo>.md each: what deliver learned of a repo without
# epicycle.json beyond its own AGENTS.md or CLAUDE.md.
CONVENTIONS_NOTES = ".notes/conventions"


class Failure(config.ConfigError):
    """The message is the user-facing reason; the command exits 1."""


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
    except UnicodeDecodeError as error:
        raise Failure(
            f"{path.name} is not valid UTF-8 ({error.reason} at byte {error.start})"
        ) from None


def imports_agents_md(lines: list[str]) -> bool:
    text = "\n".join(lines[index].rstrip("\r\n") for index in body.unfenced(lines))
    return bool(IMPORT.search(UNREAD.sub("`", text)))


def guides(primary: Path) -> list[Path]:
    """The files of the checkout primary that bring a session the repo's instructions, each once;
    its AGENTS.md where it has none."""
    agents, claude = primary / AGENTS_MD, primary / CLAUDE_MD
    if not claude.is_file():
        return [agents]
    lines = claude.read_text(encoding="utf-8", errors="replace").splitlines()
    if not agents.is_file() or one_file(primary) or imports_agents_md(lines):
        return [claude]
    return [claude, agents]


def task_excludes(root: Path) -> list[str]:
    """The globs of the instructions in all task worktrees:
    the workspace imports those of the primary checkouts."""
    escaped = re.sub(r"([*?\[\]{}()])", r"\\\1", root.as_posix())
    return [f"{escaped}/{layout.TASKS}/*/*/*/*/{name}" for name in (CLAUDE_MD, AGENTS_MD)]


def command_hooks(
    settings: object, event: str, matcher: str | None = None
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """(entry, hook) of each command hook of the event; matcher None takes any matcher."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    entries = hooks.get(event) if isinstance(hooks, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or matcher not in (None, entry.get("matcher")):
            continue
        commands = entry.get("hooks")
        for hook in commands if isinstance(commands, list) else []:
            if isinstance(hook, dict) and hook.get("type") == "command":
                yield entry, hook


def has_hook(settings: object, event: str, command: str, matcher: str | None = None) -> bool:
    return any(
        hook.get("command") == command for _, hook in command_hooks(settings, event, matcher)
    )


def other_guards(settings: object) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(entry, hook) of each guard hook the kit wrote in another form than GUARD."""
    return [
        (entry, hook)
        for entry, hook in command_hooks(settings, "PreToolUse", "Bash")
        if str(hook.get("command")).startswith(GUARD_START) and hook["command"] != GUARD
    ]


# (event, command, matcher) of Claude's session hooks.
SESSION_HOOKS = (
    ("SessionStart", ENV_HOOK, None),
    ("SessionStart", COMPACT_HOOK, "compact"),
    ("PreCompact", COMPACTING_HOOK, None),
)
# Claude Code's setting that keeps its own lines out of commits and PRs.
NO_ATTRIBUTION = {"commit": "", "pr": "", "sessionUrl": False}


def member(data: dict[str, Any], key: str, kind: type[T], rel: str, default: T) -> T:
    """data[key], set to default where missing; a value of another kind is refused."""
    value = data.setdefault(key, default)
    if not isinstance(value, kind):
        raise Failure(f"{rel}: {key} must be a JSON {'object' if kind is dict else 'array'}")
    return value


def with_hooks(data: dict[str, Any]) -> dict[str, Any]:
    """data, Claude's settings object, with the guard hook beside the user's hooks,
    in place of the kit's guard hooks of another form, and with the session hooks."""
    hooks = member(data, "hooks", dict, CLAUDE_SETTINGS, {})
    entries = member(hooks, "PreToolUse", list, f"{CLAUDE_SETTINGS}: hooks", [])
    # Bash matcher only: the guard reads Bash payloads.
    others = other_guards(data)
    guarded = has_hook(data, "PreToolUse", GUARD, "Bash")
    if others and not guarded:
        others.pop(0)[1]["command"] = GUARD
    elif not guarded:
        entries.append({"matcher": "Bash", "hooks": [{"type": "command", "command": GUARD}]})
    for entry, hook in others:
        entry["hooks"].remove(hook)
        if not entry["hooks"]:
            entries.remove(entry)
    for event, command, matcher in SESSION_HOOKS:
        if not has_hook(data, event, command, matcher):
            entry: dict[str, Any] = {} if matcher is None else {"matcher": matcher}
            entry["hooks"] = [{"type": "command", "command": command}]
            member(hooks, event, list, f"{CLAUDE_SETTINGS}: hooks", []).append(entry)
    return data


def user_settings() -> int:
    """Prints the text of ~/.claude/settings.json for a cloud session,
    which starts before its workspace is there and so runs no hook of the workspace's settings."""
    print(json_text(with_hooks({"attribution": NO_ATTRIBUTION}), None), end="")
    return 0


def with_guard(data: dict[str, Any], excludes: list[str]) -> dict[str, Any]:
    """with_hooks(data), with the ask entries and the claudeMdExcludes of excludes."""
    with_hooks(data)
    allowed = member(data, "permissions", dict, CLAUDE_SETTINGS, {})
    present = member(allowed, "ask", list, f"{CLAUDE_SETTINGS}: permissions", [])
    present += [entry for entry in ASK if entry not in present]
    excluded = member(data, "claudeMdExcludes", list, CLAUDE_SETTINGS, [])
    excluded += [entry for entry in excludes if entry not in excluded]
    return data


def settings_gaps(data: dict[str, Any], excludes: list[str]) -> list[str]:
    """Each thing with_guard would add to the settings data or change in them."""
    gaps = []
    if other_guards(data):
        gaps.append("has another version of the guard hook `epc guard`")
    elif not has_hook(data, "PreToolUse", GUARD, "Bash"):
        gaps.append("has no guard hook `epc guard` for Bash")
    gaps += [
        f"has no {event} hook `{command}`"
        for event, command, matcher in SESSION_HOOKS
        if not has_hook(data, event, command, matcher)
    ]
    allowed = data["permissions"] if isinstance(data.get("permissions"), dict) else {}
    present = allowed["ask"] if isinstance(allowed.get("ask"), list) else []
    gaps += [f"has no permissions.ask entry {entry}" for entry in ASK if entry not in present]
    held = data["claudeMdExcludes"] if isinstance(data.get("claudeMdExcludes"), list) else []
    gaps += [f"has no claudeMdExcludes entry {entry}" for entry in excludes if entry not in held]
    return gaps


def lock_folder() -> Path:
    return lock.lock_paths()[0]


def allow_writes(data: dict[str, Any]) -> list[Any]:
    sandbox = member(data, "sandbox", dict, CLAUDE_SETTINGS, {})
    filesystem = member(sandbox, "filesystem", dict, f"{CLAUDE_SETTINGS}: sandbox", {})
    return member(filesystem, "allowWrite", list, f"{CLAUDE_SETTINGS}: sandbox.filesystem", [])


def json_text(data: object, before: str | None) -> str:
    indent = re.search(r"\n([ \t]+)\S", before or "")
    return json.dumps(data, indent=indent.group(1) if indent else 2, ensure_ascii=False) + "\n"


def read_json(path: Path, rel: str) -> tuple[str, dict[str, Any]]:
    """(text, JSON object) of the file at path; ("", {}) if it is missing."""
    if not path.exists():
        return "", {}
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except OSError as error:
        raise Failure(f"cannot read {rel}: {error.strerror or error}")
    except ValueError as error:
        raise Failure(f"{rel} is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise Failure(f"{rel} must be a JSON object")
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
    """Has write make folder anew at a path beside it, then renames that into place.
    What was there, a file or a link too, goes,
    unless placed says that another process has put the wanted folder there meanwhile."""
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


class Harness:
    """The harness of the workspace, by the kit at source.

    tree     the kit its links lead to: the workspace's copy of source,
             or source itself, a primary checkout, where the workspace runs that
    dry      writes nothing; stale names each piece a write would change
    changed  the paths written or removed, relative to root
    stale    each piece missing or differing, with how
    notes    each entry left out, with why
    refused  why AGENTS.md or CLAUDE.md of the root could not be written
    """

    def __init__(self, workspace: layout.Workspace, source: str | Path, dry: bool = False) -> None:
        self.workspace, self.source, self.dry = workspace, Path(source), dry
        self.root = Path(workspace.root)
        self.copies = workspace.version != layout.MAIN
        self.tree = self.root / KIT_COPY if self.copies else self.source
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
                layout.write_whole(path, text, 0o755 if executable else None)
        self.changed.append(self.rel(path))

    def target(self, link: Path) -> tuple[str, ...] | None:
        """The parts of link's target relative to the root, read lexically; None outside it."""
        target = os.path.normpath(link.parent / os.readlink(link))
        rel = os.path.relpath(target, self.root)
        return None if rel == ".." or rel.startswith(f"..{os.sep}") else tuple(Path(rel).parts)

    def owned(self, link: Path, rel: str, key: str) -> bool:
        """Whether link, an entry of the harness folder rel, is one the harness writes:
        a link to the entry key/<name> of the kit's copy or of a primary checkout,
        or to a primary's own rel/<name>."""
        if not link.is_symlink():
            return False
        parts, name = self.target(link), link.name
        if parts is None:
            return False
        if parts == (*Path(KIT_COPY).parts, key, name):
            return True
        for _, primary in self.primaries():
            base = Path(os.path.relpath(primary, self.root)).parts
            if parts in (base + tuple(rel.split("/")) + (name,), base + (key, name)):
                return True
        return False

    def folder(self, rel: str) -> Path | None:
        """The harness folder rel; None, with a note, where a link or file holds its place."""
        folder = self.root / rel
        for at in (folder.parent, folder):
            if at == self.root:
                continue
            if at.is_symlink() or (at.exists() and not at.is_dir()):
                self.note(
                    f"{self.rel(at)} is a {'link' if at.is_symlink() else 'file'}; epc writes nothing there"
                )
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
                self.note(
                    f"{rel}/{name} is the workspace's own; epc keeps it and adds no link there"
                )
                continue
            self.link(path, value)

    def kit_copy(self) -> None:
        """Replaces KIT_COPY whole where it differs from the kit,
        and removes it where the links lead elsewhere."""
        copy = self.root / KIT_COPY
        there = os.path.lexists(copy)
        wanted = self.copied() if self.copies else {}
        paths = differing(copy, wanted)
        if paths == [] if self.copies else not there:
            return
        self.changed.append(KIT_COPY)
        if self.dry:
            state = "is no longer needed"
            if self.copies:
                state = "is a link or a file, not a folder" if there else "is missing"
            if self.copies and paths:
                more = f" and {len(paths) - 3} more" if len(paths) > 3 else ""
                state = f"differs from the kit in {', '.join(paths[:3])}{more}"
            self.stale.append(f"{KIT_COPY} {state}")
            return

        def write(target: Path) -> None:
            for rel, (data, executable) in wanted.items():
                path = target / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                if executable:
                    path.chmod(0o755)
            compile_library(target)

        try:
            if self.copies:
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
        release = launcher.own_release(self.source) or launcher.NO_RELEASE
        return {**found, RELEASE: (f"{release}\n".encode(), False)}

    def links(self) -> None:
        for rel, (key, suffix) in LINKS.items():
            kit = {name: self.rel(self.tree / key / name) for name in self.kit_names(key, suffix)}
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
        if not imports_agents_md(lines):
            newline = newline_of(lines)
            lines[:0] = [f"@{AGENTS_MD}{newline}", *([newline] if lines else [])]
            self.write_file(path, "".join(lines))

    def gh_shim(self) -> None:
        if self.folder(str(Path(GH_SHIM).parent)) is not None:
            self.write_file(
                self.root / GH_SHIM,
                GH_SHIM_TEXT.format(lib=f"{self.rel(self.tree)}/lib"),
                executable=True,
            )

    def settings(self) -> None:
        path = self.root / CLAUDE_SETTINGS
        if self.folder(str(Path(CLAUDE_SETTINGS).parent)) is None or not self.writable(path):
            return
        text, data = read_json(path, CLAUDE_SETTINGS)
        excludes = task_excludes(self.root)
        data = with_guard(data, excludes)
        if self.dry and text:
            gaps = settings_gaps(json.loads(text), excludes)
            self.stale += [f"{CLAUDE_SETTINGS} {gap}" for gap in gaps]
        elif not text or json.loads(text) != data:
            self.write_file(path, json_text(data, text))

    def sandbox(self) -> None:
        folder = lock_folder()
        if not self.dry:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self.note(
                    f"cannot create the lock folder {folder}: {error.strerror or error}; run `mkdir -p {shlex.quote(str(folder))}`"
                )
        path = self.root / CLAUDE_SETTINGS
        if self.folder(str(Path(CLAUDE_SETTINGS).parent)) is not None and self.writable(path):
            text, data = read_json(path, CLAUDE_SETTINGS)
            allowed = allow_writes(data)
            if str(folder) not in allowed:
                allowed.append(str(folder))
                if self.dry:
                    if text:
                        self.stale.append(
                            f"{CLAUDE_SETTINGS} has no sandbox.filesystem.allowWrite entry {folder}"
                        )
                else:
                    self.write_file(path, json_text(data, text))

    def ignores(self) -> None:
        for rel in IGNORES:
            path = self.root / rel
            if not self.writable(path):
                continue
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            if any(
                line.strip() in (".tasks", ".tasks/", "/.tasks", "/.tasks/")
                for line in text.splitlines()
            ):
                continue
            self.write_file(
                path, text + ("\n" if text and not text.endswith("\n") else "") + IGNORED + "\n"
            )

    def vscode(self) -> None:
        path = self.root / VSCODE_SETTINGS
        if self.folder(".vscode") is None or not self.writable(path):
            return
        try:
            text, data = read_json(path, VSCODE_SETTINGS)
        except Failure as error:
            fix = f"{error}; add .tasks to git.repositoryScanIgnoredFolders there"
            self.notes.append(style.Marked(style.NEEDS, fix))
            return
        data.setdefault("git.autoRepositoryDetection", "subFolders")
        if (
            not isinstance(data.get("git.repositoryScanMaxDepth"), int)
            or data["git.repositoryScanMaxDepth"] < SCAN_DEPTH
        ):
            data["git.repositoryScanMaxDepth"] = SCAN_DEPTH
        ignored = data.setdefault("git.repositoryScanIgnoredFolders", ["node_modules"])
        if isinstance(ignored, list) and ".tasks" not in ignored:
            ignored.append(".tasks")
        if not text or json.loads(text) != data:
            self.write_file(path, json_text(data, text))

    def write(self) -> Harness:
        self.kit_copy()
        self.links()
        self.settings()
        self.sandbox()
        self.gh_shim()
        self.ignores()
        self.vscode()
        for write_instructions in (self.agents_md, self.claude_md):
            try:
                write_instructions()
            except (config.ConfigError, layout.LayoutError) as error:
                self.refused.append(str(error))
        return self


def kit_tree(workspace: layout.Workspace) -> Path:
    if workspace.version != layout.MAIN:
        return KIT
    primary = launcher.kit_primary(workspace)
    if primary is None:
        raise Failure(
            f"{workspace.root / layout.CONFIG} sets version to {layout.MAIN}, "
            f"but no primary checkout has {launcher.COMMAND} and {layout.CONFIG}; "
            "add the kit's repo to repos there, or delete the field, then run `epc sync`"
        )
    return primary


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
    The user's own entries stay.
    Nothing is written through a link; a link in a file's place is reported,
    and one in place of AGENTS.md or CLAUDE.md is refused once all else is written.
    """
    root = Path(root).resolve()
    with alone_where_possible(root):
        workspace = config.load_workspace(root)
        done = Harness(workspace, kit_tree(workspace)).write()
    for note in done.notes:
        print(f"epc: {note}")
    shown = {next((f for f in LINKS if rel.startswith(f"{f}/")), rel) for rel in done.changed}
    if shown:
        print(f"epc: wrote the harness at {done.root}: {', '.join(sorted(shown))}")
    if done.refused:
        raise Failure("; ".join(done.refused))
    return done
