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
import tomllib
from pathlib import Path

from . import check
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
    Excludes = tuple[list[str], re.Pattern[str]]  # (wanted, kit) of instruction_excludes

BLOCK = "workspace"
AGENTS_MD = check.AGENTS_MD
CLAUDE_MD = check.CLAUDE_MD
# How the kit's guard hook opens in each release: `epc sync` finds a hook of another form by it.
GUARD_START = 'command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; '
# The guard hook: `epc guard`; exit 2 blocks the command. It also holds while `epc` is upgraded.
GUARD = f'{GUARD_START}install it: {hooks.INSTALL}" >&2; exit 2; }}; epc guard || exit 2'


def session_harness() -> str | None:
    if environment.CLAUDECODE.read() == "1":
        return "claude"
    if environment.CODEX_SESSION_ID.read() or environment.CODEX_THREAD_ID.read():
        return "codex"
    return None


def in_agent_session() -> bool:
    return environment.agent_session() or session_harness() is not None


def user_only(command: str) -> None:
    """Refuses command in an agent's session."""
    if in_agent_session():
        raise Failure(f"the user runs `{command}`, in a terminal outside the agent's session")


CLAUDE_SETTINGS = ".claude/settings.json"
CODEX_HOOKS = ".codex/hooks.json"
CODEX_CONFIG = ".codex/config.toml"
# The Codex table and key holding the lock folder.
CODEX_TABLE = "sandbox_workspace_write"
CODEX_ROOTS = "writable_roots"
# The SessionStart hook: gives a Claude session the exports of `epc agent env`.
ENV_HOOK = 'epc agent env >> "$CLAUDE_ENV_FILE"'
# The SessionStart hook of the matcher compact: its output joins the compacted session's context.
COMPACT_HOOK = "epc agent compacted"
COMPACTED = (
    "The session was compacted. A skill's text above may be an old copy: "
    "load it again before you use it. If you orchestrate, then run `epc next`."
)
# The PreCompact hook: its output joins the instructions for a compaction's summary.
# `|| true`: exit 2 blocks the compaction, and a release without the command exits 2.
COMPACTING_HOOK = "epc agent compacting || true"
COMPACTING = (
    "Leave out rules that AGENTS.md, a skill or an issue holds: the session reads them again. "
    "Keep the user's decisions that are recorded nowhere else, what is in progress, "
    "and the next step."
)
# The workspace's copy of what the harness leads to in the kit, and those parts of the kit.
KIT_COPY = f"{layout.LOCAL}/kit"
COPIED = ("skills", "agents", f"blocks/{check.CORE}.md", "lib")
# The file of the copy that names its release.
RELEASE = "release"
# The folders that replace writes in, beside a folder; one older than an hour lost its process.
PLACING = ".placing-"
PLACING_SECONDS = 3600
BYTECODE = "__pycache__"
GH_SHIM = ".claude/shims/gh"
# The gh shim loads epicycle.agent from the kit's lib, {lib}, relative to the workspace root.
GH_SHIM_TEXT = """#!/usr/bin/env python3
# Written by epc: runs the next gh on PATH with the token of the agents' app for the command's repo.
import sys
from pathlib import Path

sys.dont_write_bytecode = True
lib = Path(__file__).resolve().parent.parent.parent / {lib!r}
# Else Python would take another package of this name.
if not (lib / "epicycle" / "__init__.py").is_file():
    print("epc: the gh shim finds no code in %s; run `epc sync`" % lib, file=sys.stderr)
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
# Required Claude permissions: ask before edits to .epicycle/, the kit config, each repo's config
# in every checkout, the agent settings and the gh shim. An Edit rule covers every edit tool.
# And before the command that adds a repo, whose setup, hooks and agent instructions run here.
ASK = (
    *(
        f"Edit({path})"
        for path in (
            "/.epicycle/**",
            "/epicycle.json",
            "/**/epicycle.json",
            "/.claude/settings.json",
            "/.claude/settings.local.json",
            "/.codex/hooks.json",
            f"/{GH_SHIM}",
        )
    ),
    "Bash(epc repo add:*)",
)
# Link folder -> (kit folder, suffix of an entry).
LINKS = {
    ".claude/skills": ("skills", ""),
    ".agents/skills": ("skills", ""),
    ".claude/agents": ("agents", ".md"),
}
CODEX_AGENTS = ".codex/agents"
# First line of each Codex agent epc writes; the project owns a file opening otherwise.
CODEX_HEADER = "# Written by epc from {source}; `epc sync` rewrites the file.\n"
CODEX_MARK = CODEX_HEADER.split("{")[0]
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


def own_text(claude: Path) -> bool:
    """Whether the file claude holds more than an import of AGENTS.md."""
    return bool(check.AGENTS_IMPORT.sub("", claude.read_text(errors="replace")).strip())


def instruction_excludes(workspace: layout.Workspace) -> Excludes:
    """(wanted, kit): the globs that drop second copies, and the form of any the kit writes."""
    root = re.sub(r"([*?\[\]{}()])", r"\\\1", Path(workspace.root).as_posix())
    homes = (layout.PRIMARY, f"{layout.TASKS}/*/*/*")
    wanted = []
    top = Path(workspace.root)
    # The harness writes no import through a link, so an exclude could hide the only copy.
    unimported = (
        (top / AGENTS_MD).is_symlink() or (top / CLAUDE_MD).is_symlink() and not one_file(top)
    )
    for repo in () if unimported else workspace.repos:
        primary = layout.path(workspace, repo)
        claude, agents = primary / CLAUDE_MD, primary / AGENTS_MD
        copy = claude if claude.is_file() else agents
        linked = one_file(primary)
        own = copy == claude and agents.is_file() and not linked and own_text(claude)
        if copy.is_file() and not own:
            # No exclude of the primary's file that is the import, by name or by a link.
            imported = linked or copy == guide(primary)
            wanted += [f"{root}/{home}/{repo}/{copy.name}" for home in homes[imported:]]
    main, tasks = map(re.escape, homes)
    forms = f"(?:(?:{main}|{tasks})/{layout.REPO_PATTERN}/{CLAUDE_MD}|{tasks}/{layout.REPO_PATTERN}/{AGENTS_MD})"
    return wanted, re.compile(f"{re.escape(root)}/{forms}")


def exclude_changes(data: dict[str, Any], excludes: Excludes) -> tuple[list[str], list[str]]:
    """(missing, stale) entries of the claudeMdExcludes of the settings data."""
    wanted, kit = excludes
    held = data.get("claudeMdExcludes")
    held = held if isinstance(held, list) else []
    stale = [p for p in held if isinstance(p, str) and p not in wanted and kit.fullmatch(p)]
    return [p for p in wanted if p not in held], stale


def guide(primary: Path) -> Path:
    """The file of the checkout primary with the repo's guidelines: its AGENTS.md, present or not,
    unless only a CLAUDE.md that does more than import it is there."""
    agents, claude = primary / AGENTS_MD, primary / CLAUDE_MD
    if not agents.exists() and claude.is_file() and own_text(claude):
        return claude
    return agents


def toml_string(text: str, multiline: bool = False) -> str:
    out = []
    for c in text:
        if c in '"\\':
            out.append("\\" + c)
        elif c == "\n":
            out.append("\n" if multiline else "\\n")
        elif c == "\t" or ord(c) >= 0x20 and c != "\x7f":
            out.append(c)
        else:
            out.append(f"\\u{ord(c):04x}")
    return f'"""\n{"".join(out)}"""' if multiline else f'"{"".join(out)}"'


def toml_text(text: str) -> str:
    if "'''" not in text and not any(
        c not in "\t\n" and (ord(c) < 0x20 or c == "\x7f") for c in text
    ):
        return f"'''\n{text}'''"
    return toml_string(text, multiline=True)


def codex_agent(path: str, text: str | None, source: str) -> str:
    """The Codex agent TOML for the kit agent at path, from text (None for a link or binary):
    the front matter's name and description, the Markdown body as developer_instructions;
    source names the agent in the header."""
    lines = (text or "").split("\n")
    end = next((i for i, line in enumerate(lines) if i and line.strip() == "---"), None)
    if not lines or lines[0].strip() != "---" or end is None:
        raise Failure(f"{path}: a kit agent opens with front matter between --- lines")
    fields = {}
    for line in lines[1:end]:
        key, colon, value = line.partition(":")
        if colon and not key.startswith((" ", "\t")):
            fields[key.strip()] = value.strip()
    missing = [key for key in ("name", "description") if not fields.get(key)]
    if missing:
        raise Failure(f"{path}: its front matter lacks {' and '.join(missing)}")
    # Plain one-line values only; quoted values and block scalars are refused.
    styled = [
        key for key in ("name", "description") if fields[key].startswith(('"', "'", ">", "|"))
    ]
    if styled:
        raise Failure(
            f"{path}: its front matter's {' and '.join(styled)} must be a plain value, "
            "without quotes, > or |"
        )
    body = "\n".join(lines[end + 1 :]).strip("\n") + "\n"
    return (
        CODEX_HEADER.format(source=source)
        + f"name = {toml_string(fields['name'])}\n"
        + f"description = {toml_string(fields['description'])}\n"
        + f"developer_instructions = {toml_text(body)}\n"
    )


def is_kit_codex_agent(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with open(path, "rb") as f:
        return f.readline().startswith(CODEX_MARK.encode())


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


def member(data: dict[str, Any], key: str, kind: type[T], rel: str, default: T) -> T:
    """data[key], set to default where missing; a value of another kind is refused."""
    value = data.setdefault(key, default)
    if not isinstance(value, kind):
        raise Failure(f"{rel}: {key} must be a JSON {'object' if kind is dict else 'array'}")
    return value


def with_guard(data: dict[str, Any], rel: str, excludes: Excludes | None) -> dict[str, Any]:
    """data, an agent settings object, with the guard hook beside the user's hooks,
    in place of the kit's guard hooks of another form.
    excludes is None but for Claude's settings, which also get the session hooks,
    the ask entries and these claudeMdExcludes, and lose the kit's stale ones."""
    hooks = member(data, "hooks", dict, rel, {})
    entries = member(hooks, "PreToolUse", list, f"{rel}: hooks", [])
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
    if excludes is None:
        return data
    for event, command, matcher in SESSION_HOOKS:
        if not has_hook(data, event, command, matcher):
            entry: dict[str, Any] = {} if matcher is None else {"matcher": matcher}
            entry["hooks"] = [{"type": "command", "command": command}]
            member(hooks, event, list, f"{rel}: hooks", []).append(entry)
    allowed = member(data, "permissions", dict, rel, {})
    present = member(allowed, "ask", list, f"{rel}: permissions", [])
    present += [entry for entry in ASK if entry not in present]
    missing, stale = exclude_changes(data, excludes)
    if missing or stale:
        excluded = member(data, "claudeMdExcludes", list, rel, [])
        excluded[:] = [p for p in excluded if p not in stale] + missing
    return data


def settings_gaps(data: dict[str, Any], excludes: Excludes | None) -> list[str]:
    """Each thing with_guard would add to the agent settings data, change in them or remove."""
    gaps = []
    if other_guards(data):
        gaps.append("holds the guard hook `epc guard` in another form")
    elif not has_hook(data, "PreToolUse", GUARD, "Bash"):
        gaps.append("lacks the guard hook `epc guard` of the Bash matcher")
    if excludes is None:
        return gaps
    gaps += [
        f"lacks the {event} hook `{command}`"
        for event, command, matcher in SESSION_HOOKS
        if not has_hook(data, event, command, matcher)
    ]
    allowed = data["permissions"] if isinstance(data.get("permissions"), dict) else {}
    present = allowed["ask"] if isinstance(allowed.get("ask"), list) else []
    gaps += [f"lacks the permissions.ask entry {entry}" for entry in ASK if entry not in present]
    missing, stale = exclude_changes(data, excludes)
    gaps += [f"lacks the claudeMdExcludes entry {p}" for p in missing]
    gaps += [f"holds the stale claudeMdExcludes entry {p}" for p in stale]
    return gaps


def lock_folder() -> Path:
    return lock.lock_paths()[0]


def allow_writes(data: dict[str, Any], rel: str) -> list[Any]:
    sandbox = member(data, "sandbox", dict, rel, {})
    filesystem = member(sandbox, "filesystem", dict, f"{rel}: sandbox", {})
    return member(filesystem, "allowWrite", list, f"{rel}: sandbox.filesystem", [])


def codex_roots_line(folder: str | Path) -> str:
    return f"{CODEX_ROOTS} = [{toml_string(str(folder))}]"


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
    except (OSError, ValueError) as error:
        raise Failure(f"{rel} is no JSON file epc can read: {error}")
    if not isinstance(data, dict):
        raise Failure(f"{rel} must hold a JSON object")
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
    """

    def __init__(self, workspace: layout.Workspace, source: str | Path, dry: bool = False) -> None:
        self.workspace, self.source, self.dry = workspace, Path(source), dry
        self.root = Path(workspace.root)
        self.copies = workspace.version != layout.MAIN
        self.tree = self.root / KIT_COPY if self.copies else self.source
        self.changed, self.stale, self.notes = [], [], []

    def remove(self, path: Path) -> None:
        rel = self.rel(path)
        if self.dry:
            self.stale.append(f"{rel} is stale")
        else:
            path.unlink()
        self.changed.append(rel)

    def link(self, path: Path, value: str | Path) -> None:
        rel = self.rel(path)
        if self.dry:
            if path.is_symlink():
                self.stale.append(
                    f"{rel} points at {os.readlink(path)}; the harness links it to {value}"
                )
            elif path.exists():
                self.stale.append(
                    f"{rel} is a file; the harness replaces it with its link to {value}"
                )
            else:
                self.stale.append(f"{rel} is missing; the harness links it to {value}")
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
                self.note(f"{self.rel(at)} is a link; the harness leaves it as it is")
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
                "lacks its executable mode"
                if same
                else "differs from what the harness writes"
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

    def owned(self, link: Path, rel: str, key: str | None) -> bool:
        """Whether link, an entry of the harness folder rel, is one the harness writes:
        a link to the entry key/<name> of the kit's copy or of a primary checkout,
        or to a primary's own rel/<name>."""
        if not link.is_symlink():
            return False
        parts, name = self.target(link), link.name
        if parts is None:
            return False
        if key and parts == (*Path(KIT_COPY).parts, key, name):
            return True
        for _, primary in self.primaries():
            base = Path(os.path.relpath(primary, self.root)).parts
            if parts == base + tuple(rel.split("/")) + (name,) or (
                key and parts == base + (key, name)
            ):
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
                    f"{self.rel(at)} is a {'link' if at.is_symlink() else 'file'}; the harness writes nothing "
                    f"under {self.rel(at)}"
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

    def repo_entries(
        self,
        rel: str,
        wanted: dict[str, tuple[str, str]],
        kit: Container[str],
        keep: Callable[[Path], bool] = lambda entry: True,
    ) -> None:
        """Adds to wanted a link to each own entry of a repo, in its primary's folder rel,
        leaving out a name two repos share and a name kit takes;
        keep(path) tells a repo's own entry, by default each entry."""
        found = {}
        for repo, primary in self.primaries():
            folder = primary / rel
            if folder.is_dir() and not folder.is_symlink():
                for entry in sorted(folder.iterdir()):
                    if keep(entry):
                        found.setdefault(entry.name, []).append((repo, entry))
        for name, holders in sorted(found.items()):
            if len(holders) > 1:
                self.notes.append(
                    f"{rel}/{name} is left out: the repos {', '.join(r for r, _ in holders)} each "
                    "hold one"
                )
            elif name in kit:
                self.notes.append(
                    f"{rel}/{name} of the repo {holders[0][0]} is left out: the kit's takes the name"
                )
            else:
                wanted[name] = ("link", self.rel(holders[0][1]))

    def place(self, rel: str, key: str | None, wanted: dict[str, tuple[str, str]]) -> None:
        """Makes the folder rel hold wanted,
        name -> ("link", target relative to the root) or ("file", text).
        Removes the harness's other entries and keeps the user's.
        key is the kit tree's folder of a link folder, None for the Codex agents folder."""
        folder = self.folder(rel)
        if folder is None:
            return
        wanted = {
            name: (kind, os.path.relpath(self.root / value, folder) if kind == "link" else value)
            for name, (kind, value) in wanted.items()
        }
        replaced = (
            set()
        )  # a dry run's links pointing elsewhere and the kit Codex agents it replaces
        if folder.is_dir():
            for entry in sorted(folder.iterdir()):
                if self.owned(entry, rel, key):
                    if wanted.get(entry.name) != ("link", os.readlink(entry)):
                        if self.dry and entry.name in wanted:
                            replaced.add(entry.name)
                        else:
                            self.remove(entry)
                elif (
                    key is None
                    and is_kit_codex_agent(entry)
                    and wanted.get(entry.name, ("",))[0] != "file"
                ):
                    if self.dry and entry.name in wanted:
                        replaced.add(entry.name)
                    else:
                        self.remove(entry)
        for name, (kind, value) in sorted(wanted.items()):
            path = folder / name
            if kind == "link" and path.is_symlink() and os.readlink(path) == value:
                continue
            if kind == "file" and is_kit_codex_agent(path):
                self.write_file(path, value)
                continue
            if (path.exists() or path.is_symlink()) and name not in replaced:
                self.note(
                    f"{rel}/{name} belongs to the workspace and stays; the harness leaves it out"
                )
                continue
            if kind == "link":
                self.link(path, value)
            else:
                self.write_file(path, value)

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
            state = "is stale"
            if self.copies:
                state = "is no folder" if there else "is missing"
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
            kit = {
                name: ("link", self.rel(self.tree / key / name))
                for name in self.kit_names(key, suffix)
            }
            wanted = dict(kit)
            self.repo_entries(rel, wanted, kit)
            self.place(rel, key, wanted)

    def codex_agents(self) -> None:
        wanted = {}
        tree = self.rel(self.tree)
        for name in self.kit_names("agents", ".md"):
            path = self.source / "agents" / name
            try:
                text = None if path.is_symlink() else path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                text = None
            wanted[f"{path.stem}.toml"] = (
                "file",
                codex_agent(f"agents/{name}", text, f"{tree}/agents/{name}"),
            )
        kit = dict(wanted)
        self.repo_entries(CODEX_AGENTS, wanted, kit, lambda entry: entry.suffix == ".toml")
        self.place(CODEX_AGENTS, None, wanted)

    def holds_core(self) -> bool:
        for _, primary in self.primaries():
            if not (primary / layout.CONFIG).is_file():
                continue
            try:
                found = check.find_blocks(AGENTS_MD, check.read_lines(primary, AGENTS_MD))
            except config.ConfigError:
                continue
            if any(block.name == check.CORE for block in found):
                return True
        return False

    def block_text(self, held: set[str], current: set[str]) -> str:
        """The workspace block: the kit's text,
        then an import of the kit's core block
        where the AGENTS.md of no primary holding epicycle.json has it,
        then an import of each repo's primary guide,
        followed for a repo without epicycle.json by one of its conventions note, present or not.
        A repo whose primary checkout is missing keeps the imports that current holds,
        the lines of the block now.
        Imports held, those the user's text has, are left out."""
        source = self.source / "blocks" / f"{BLOCK}.md"
        text = (source if source.is_file() else KIT / "blocks" / f"{BLOCK}.md").read_text(
            encoding="utf-8"
        )
        core = f"blocks/{check.CORE}.md"
        held_core = (self.source / core).is_file()
        imports = [f"@{self.rel(self.tree / core)}"] if held_core and not self.holds_core() else []
        for repo in self.workspace.repos:
            primary = layout.path(self.workspace, repo)
            note = conventions_note(self.workspace, repo)
            kit = (primary / layout.CONFIG).is_file()
            wanted = [f"@{self.rel(path)}" for path in (guide(primary), *([] if kit else [note]))]
            if not (primary / ".git").exists():
                every = (primary / AGENTS_MD, primary / CLAUDE_MD, note)
                kept = [f"@{self.rel(path)}" for path in every]
                wanted = [line for line in kept if line in current] or wanted
            imports += wanted
        imports = [line for line in imports if line not in held]
        return text.rstrip("\n") + "\n" + ("\n" + "\n".join(imports) + "\n" if imports else "")

    def agents_md(self) -> None:
        path = self.root / AGENTS_MD
        if not self.writable(path):
            return
        lines = check.read_lines(self.root, AGENTS_MD)
        found = [b for b in check.find_blocks(AGENTS_MD, lines) if b.name == BLOCK]
        inside = {i for b in found for i in range(b.start, b.end + 1)}
        held = {
            word
            for i, line in check.outside_code(lines)
            if i not in inside
            for word in line.split()
        }
        text = self.block_text(held, {lines[i].strip() for i in inside})
        if not found:
            lines = check.with_block(lines, BLOCK, text)
        else:
            newline = "\r\n" if lines[found[0].start].endswith("\r\n") else "\n"
            content = check.block_body(text, newline)
            for block in reversed(found):
                lines = lines[: block.start + 1] + content + lines[block.end :]
        self.write_file(path, "".join(lines))

    def claude_md(self) -> None:
        path = self.root / CLAUDE_MD
        if not path.exists() and not path.is_symlink():
            return self.write_file(path, f"@{AGENTS_MD}\n")
        if one_file(self.root) or not self.writable(path):
            return
        lines = check.read_lines(self.root, CLAUDE_MD)
        if any(check.AGENTS_IMPORT.search(line) for _, line in check.outside_code(lines)):
            return
        text = "".join(lines)
        self.write_file(
            path,
            text
            + ("" if not text or text.endswith("\n") else "\n")
            + ("\n" if text.strip() else "")
            + f"@{AGENTS_MD}\n",
        )

    def gh_shim(self) -> None:
        if self.folder(str(Path(GH_SHIM).parent)) is not None:
            self.write_file(
                self.root / GH_SHIM,
                GH_SHIM_TEXT.format(lib=f"{self.rel(self.tree)}/lib"),
                executable=True,
            )

    def settings(self) -> None:
        for rel, claude in ((CLAUDE_SETTINGS, True), (CODEX_HOOKS, False)):
            path = self.root / rel
            if self.folder(str(Path(rel).parent)) is None or not self.writable(path):
                continue
            text, data = read_json(path, rel)
            excludes = instruction_excludes(self.workspace) if claude else None
            data = with_guard(data, rel, excludes)
            if self.dry and text:
                self.stale += [f"{rel} {gap}" for gap in settings_gaps(json.loads(text), excludes)]
            elif not text or json.loads(text) != data:
                self.write_file(path, json_text(data, text))
                if rel == CODEX_HOOKS and not self.dry:
                    self.note(f"Codex runs the hook of {rel} once you approve it: run `/hooks`")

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
            allowed = allow_writes(data, CLAUDE_SETTINGS)
            if str(folder) not in allowed:
                allowed.append(str(folder))
                if self.dry:
                    if text:
                        self.stale.append(
                            f"{CLAUDE_SETTINGS} lacks the sandbox.filesystem.allowWrite entry {folder}"
                        )
                else:
                    self.write_file(path, json_text(data, text))
        path = self.root / CODEX_CONFIG
        if self.folder(str(Path(CODEX_CONFIG).parent)) is None or not self.writable(path):
            return
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        except (OSError, UnicodeDecodeError) as error:
            raise Failure(f"{CODEX_CONFIG} is no text file epc can read: {error}")
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            self.note(
                style.Marked(
                    style.NEEDS,
                    f"{CODEX_CONFIG} does not parse as TOML: {error}; the harness leaves it as it "
                    f"is: fix it, with `{toml_string(str(folder))}` in {CODEX_TABLE}.{CODEX_ROOTS}",
                )
            )
            return
        if CODEX_TABLE in data:
            held = data[CODEX_TABLE]
            roots = held.get(CODEX_ROOTS) if isinstance(held, dict) else None
            if not isinstance(roots, list) or folder not in (
                Path(root) for root in roots if isinstance(root, str)
            ):
                self.note(
                    style.Marked(
                        style.NEEDS,
                        f"{CODEX_CONFIG} names {CODEX_TABLE} and lacks the lock folder in its "
                        f"{CODEX_ROOTS}; the harness leaves it as it is: add "
                        f"`{toml_string(str(folder))}` there",
                    )
                )
            return
        table = f"[{CODEX_TABLE}]\n{codex_roots_line(folder)}\n"
        if self.dry and path.is_file():
            self.stale.append(
                f"{CODEX_CONFIG} lacks the table [{CODEX_TABLE}] holding the lock folder {folder} in "
                f"{CODEX_ROOTS}"
            )
            return
        self.write_file(
            path,
            text
            + ("\n" if text and not text.endswith("\n") else "")
            + ("\n" if text.strip() else "")
            + table,
        )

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
            by_hand = f"{error}; set git.repositoryScanIgnoredFolders to skip .tasks there by hand"
            self.notes.append(style.Marked(style.NEEDS, by_hand))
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
        self.codex_agents()
        self.agents_md()
        self.claude_md()
        self.settings()
        self.sandbox()
        self.gh_shim()
        self.ignores()
        self.vscode()
        return self


def kit_tree(workspace: layout.Workspace) -> Path:
    if workspace.version != layout.MAIN:
        return KIT
    primary = launcher.kit_primary(workspace)
    if primary is None:
        raise Failure(
            f"{workspace.root / layout.CONFIG} sets version to {layout.MAIN}, "
            f"and no primary checkout holds {launcher.COMMAND} and {layout.CONFIG}; "
            "list the kit's repo, then run `epc sync`, or delete the field"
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
            print(f"epc: goes on without the workspace's lock: {refusal}", file=sys.stderr)
        yield


def write(root: str | Path) -> Harness:
    """Writes the harness of the workspace at root, by the config it holds once its turn comes.
    The user's own entries stay.
    Nothing is written through a link; a link in a file's place is reported.
    """
    root = Path(root).resolve()
    with alone_where_possible(root):
        workspace = config.load_workspace(root)
        done = Harness(workspace, kit_tree(workspace)).write()
    for note in done.notes:
        print(f"epc: {note}")
    folders = (*LINKS, CODEX_AGENTS)
    shown = {next((f for f in folders if rel.startswith(f"{f}/")), rel) for rel in done.changed}
    if shown:
        print(f"epc: wrote the harness at {done.root}: {', '.join(sorted(shown))}")
    return done
