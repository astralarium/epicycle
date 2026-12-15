"""The workspace root as the agent harness: the files a session opened at the workspace loads.

At the workspace root:

  AGENTS.md                 the kit's workspace block, stating the layout and importing the kit
                            tree's conventions block, where no primary checkout's AGENTS.md holds
                            it, and each primary checkout's AGENTS.md; the user's text stays
                            outside it
  CLAUDE.md                 imports AGENTS.md
  .claude/settings.json     the guard hook, `epc guard`, a SessionStart hook appending
                            `epc agent env` to CLAUDE_ENV_FILE, the deny and ask entries, and the
                            lock folder's absolute path under sandbox.filesystem.allowWrite
  .claude/shims/gh          the gh shim: runs gh with the token of the agents' app for the
                            command's repo, through the kit tree's epicycle.agent
  .codex/hooks.json         the guard hook, `epc guard`
  .codex/config.toml        the lock folder's absolute path under
                            sandbox_workspace_write.writable_roots: a table of its own, added
                            where no line names sandbox_workspace_write; a file naming it stays
                            as it is, its missing entry reported with the entry to add
  .claude/skills, .agents/skills, .claude/agents
                            links to the skills and agents of the kit tree the workspace pins
                            (its version folder, or the primary checkout for main), and to each
                            repo's own, as the same folders of its primary checkout hold them
  .codex/agents             a Codex agent per kit agent, and a link to each repo's own
  .ignore, .gitignore       hide .tasks/
  .vscode/settings.json     Source Control finds the primary checkouts and feature worktrees and
                            skips .tasks/

A rerun changes only what differs. The user's own text, entries and files stay: a name the user's
own file holds, a name two repos share and a repo's name the kit takes stay unlinked, each
reported. The harness claims a link alone whose target is one it writes; it writes through no
link and leaves a link in a harness file's or folder's place as it is, reported. The lock folder,
`lock/` of the cache folder (lib/epicycle/lock.py), is created where missing. A dry run
(`epc doctor`) changes nothing and names each piece a write would change, each missing sandbox
entry among them.
"""

import json
import os
import re
from pathlib import Path

from . import check, config, hooks, launcher, layout, lock

# The kit holding this module: lib/epicycle/harness.py.
KIT = Path(__file__).resolve().parent.parent.parent
BLOCK = "workspace"
AGENTS_MD = check.AGENTS_MD
CLAUDE_MD = check.CLAUDE_MD
# The guard hook: `epc guard`, blocking (exit 2) where epc is missing from PATH, as an agent takes
# any other failing exit for a pass.
GUARD = ('command -v epc >/dev/null 2>&1 || { echo "epc guard: epc is missing from PATH; install it: '
         f'{hooks.INSTALL}" >&2; exit 2; }}; exec epc guard')
# The guard commands GUARD replaces: a checkout's kit copy's, and the bare `epc guard`.
CHECKOUT_GUARDS = ('"$CLAUDE_PROJECT_DIR"/.epicycle/bin/guard-git-command',
                   '"$(git rev-parse --show-toplevel)/.epicycle/bin/guard-git-command"')
REPLACED_GUARDS = (*CHECKOUT_GUARDS, "epc guard")
CLAUDE_SETTINGS = ".claude/settings.json"
CODEX_HOOKS = ".codex/hooks.json"
CODEX_CONFIG = ".codex/config.toml"
# The Codex table and key holding the lock folder, read in .codex/config.toml as text.
CODEX_TABLE = "sandbox_workspace_write"
CODEX_ROOTS = "writable_roots"
# A TOML string as written: a basic or literal one, multi-line or of one line.
TOML_STRING = re.compile(r'"""(?:[^\\]|\\.)*?"""|\'\'\'.*?\'\'\'|"(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\'', re.S)
TOML_KEY_PART = re.compile(r"""[A-Za-z0-9_-]+|"[^"\n]*"|'[^'\n]*'""")
# A key/value pair: its key, dotted or not, and its value.
TOML_PAIR = re.compile(rf"((?:{TOML_KEY_PART.pattern})(?:\s*\.\s*(?:{TOML_KEY_PART.pattern}))*)\s*=\s*(.*)", re.S)
TOML_ARRAY_TOKEN = re.compile(TOML_STRING.pattern + r"|[\[\]]", re.S)
# A token of an inline table: the writable_roots key, from the brace or comma before it up to its
# value; a string; a bracket or a brace.
CODEX_INLINE_TOKEN = re.compile(
    r"""(?P<roots>[{,]\s*(?:writable_roots|"writable_roots"|'writable_roots')\s*=\s*)|"""
    + TOML_STRING.pattern + r"|[\[\]{}]", re.S)
# The SessionStart hook giving a Claude session the exports of epc agent env.
ENV_HOOK = 'epc agent env >> "$CLAUDE_ENV_FILE"'
GH_SHIM = ".claude/shims/gh"
# The gh shim, loading epicycle.agent from the kit tree's lib, {lib} relative to the workspace root.
GH_SHIM_TEXT = """#!/usr/bin/env python3
# Written by epc: runs the next gh on PATH with the token of the agents' app for the command's repo.
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / {lib!r}))
from epicycle import agent  # noqa: E402

sys.exit(agent.gh(sys.argv[1:], __file__))
"""
# Required Claude permissions: deny skipping the commit hooks; ask before edits to the kit
# (.epicycle/), the kit config, the agent settings and the gh shim.
DENY = (
    "Bash(git commit --no-verify:*)",
    "Bash(git commit -n:*)",
)
ASK = tuple(
    f"{tool}({path})"
    for path in ("/.epicycle/**", "/epicycle.json", "/.claude/settings.json",
                 "/.claude/settings.local.json", "/.codex/hooks.json", f"/{GH_SHIM}")
    for tool in ("Edit", "Write")
)
# The workspace asks also before edits to each repo's config, in every checkout.
WORKSPACE_ASK = ASK + tuple(f"{tool}(/**/epicycle.json)" for tool in ("Edit", "Write"))
# Link folder -> (kit folder, suffix of an entry).
LINKS = {".claude/skills": ("skills", ""), ".agents/skills": ("skills", ""), ".claude/agents": ("agents", ".md")}
CODEX_AGENTS = ".codex/agents"
# First line of each Codex agent epc writes; a file opening otherwise is the project's own.
CODEX_HEADER = "# Written by epc from {source}; epc install and update rewrite it.\n"
CODEX_MARK = CODEX_HEADER.split("{")[0]
IGNORES = (".ignore", ".gitignore")
IGNORED = ".tasks/"
VSCODE_SETTINGS = ".vscode/settings.json"
# The depth of a checkout below the workspace root: <folder>/<repo>.
SCAN_DEPTH = 2
# A checkout-level kit link: ../../.epicycle/<folder>/<name>.
CHECKOUT_LINK = f"../../{layout.VERSIONS}/"


class Failure(config.ConfigError):
    """A harness file epc cannot write; the message says why."""


# --- Codex agents ------------------------------------------------------------------------


def toml_string(text, multiline=False):
    """A TOML basic string holding text; multiline: a multi-line one, text ending in a newline."""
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


def toml_text(text):
    """A TOML multi-line string holding text, which ends in a newline: literal where text allows."""
    if "'''" not in text and not any(c not in "\t\n" and (ord(c) < 0x20 or c == "\x7f") for c in text):
        return f"'''\n{text}'''"
    return toml_string(text, multiline=True)


def codex_agent(path, text, source):
    """The Codex agent TOML for the kit agent at path, its text (None for a link or binary): its
    front matter's name and description and its Markdown body as developer_instructions; source
    names the agent in the header."""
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
    # A plain one-line value alone: quoted values and block scalars stay unread.
    styled = [key for key in ("name", "description") if fields[key].startswith(('"', "'", ">", "|"))]
    if styled:
        raise Failure(f"{path}: its front matter's {' and '.join(styled)} must be a plain value, "
                      "without quotes, > or |")
    body = "\n".join(lines[end + 1:]).strip("\n") + "\n"
    return (CODEX_HEADER.format(source=source)
            + f"name = {toml_string(fields['name'])}\n"
            + f"description = {toml_string(fields['description'])}\n"
            + f"developer_instructions = {toml_text(body)}\n")


def is_kit_codex_agent(path):
    """path is a Codex agent epc wrote."""
    if path.is_symlink() or not path.is_file():
        return False
    with open(path, "rb") as f:
        return f.readline().startswith(CODEX_MARK.encode())


# --- settings ----------------------------------------------------------------------------


def has_hook(settings, command):
    """settings holds a PreToolUse hook of the Bash matcher running command."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        # A matcher of Bash alone: the guard reads Bash payloads only.
        if not isinstance(entry, dict) or entry.get("matcher") != "Bash":
            continue
        commands = entry.get("hooks")
        for hook in commands if isinstance(commands, list) else []:
            if isinstance(hook, dict) and hook.get("type") == "command" and hook.get("command") == command:
                return True
    return False


def has_env_hook(settings):
    """settings holds a SessionStart hook running ENV_HOOK."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    entries = hooks.get("SessionStart") if isinstance(hooks, dict) else None
    return any(isinstance(hook, dict) and hook.get("type") == "command" and hook.get("command") == ENV_HOOK
               for entry in (entries if isinstance(entries, list) else []) if isinstance(entry, dict)
               for hook in (entry.get("hooks") if isinstance(entry.get("hooks"), list) else []))


def member(data, key, kind, rel, default):
    """data[key], set to default where missing; a value of another kind is refused."""
    value = data.setdefault(key, default)
    if not isinstance(value, kind):
        raise Failure(f"{rel}: {key} must be a JSON {'object' if kind is dict else 'array'}")
    return value


def with_guard(data, rel, claude):
    """data, an agent settings object, holding the guard hook in place of a checkout's guard, and
    for Claude's settings the SessionStart hook and the deny and ask entries."""
    hooks = member(data, "hooks", dict, rel, {})
    entries = member(hooks, "PreToolUse", list, f"{rel}: hooks", [])
    for entry in list(entries):
        commands = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(commands, list):
            continue
        kept = [hook for hook in commands if not (isinstance(hook, dict) and hook.get("command") in REPLACED_GUARDS)]
        if len(kept) != len(commands):
            if kept:
                entry["hooks"] = kept
            else:
                entries.remove(entry)
    if not has_hook(data, GUARD):
        entries.append({"matcher": "Bash", "hooks": [{"type": "command", "command": GUARD}]})
    if claude and not has_env_hook(data):
        member(hooks, "SessionStart", list, f"{rel}: hooks", []).append(
            {"hooks": [{"type": "command", "command": ENV_HOOK}]})
    if claude:
        allowed = member(data, "permissions", dict, rel, {})
        for kind, wanted in (("deny", DENY), ("ask", WORKSPACE_ASK)):
            present = member(allowed, kind, list, f"{rel}: permissions", [])
            present += [entry for entry in wanted if entry not in present]
    return data


def guard_commands(settings):
    """The command of each PreToolUse hook settings holds."""
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    return [hook.get("command") for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
            for hook in entry["hooks"] if isinstance(hook, dict)]


def settings_gaps(data, claude):
    """Each way the agent settings data differ from with_guard's: a missing guard hook, a checkout's
    guard and, for Claude's settings, a missing SessionStart hook and each missing deny and ask
    entry."""
    gaps = [] if has_hook(data, GUARD) else ["lacks the guard hook `epc guard` of the Bash matcher"]
    gaps += [f"holds the guard `{command}`, which the guard hook replaces"
             for command in guard_commands(data) if command in REPLACED_GUARDS]
    if claude and not has_env_hook(data):
        gaps.append(f"lacks the SessionStart hook `{ENV_HOOK}`")
    allowed = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
    for kind, wanted in (("deny", DENY), ("ask", WORKSPACE_ASK)) if claude else ():
        present = allowed.get(kind) if isinstance(allowed.get(kind), list) else []
        gaps += [f"lacks the permissions.{kind} entry {entry}" for entry in wanted if entry not in present]
    return gaps


def lock_folder():
    """The lock folder, `lock/` of the cache folder, as an absolute real path."""
    return lock.lock_paths()[0]


def allow_writes(data, rel):
    """sandbox.filesystem.allowWrite of the Claude settings data, created where missing."""
    sandbox = member(data, "sandbox", dict, rel, {})
    filesystem = member(sandbox, "filesystem", dict, f"{rel}: sandbox", {})
    return member(filesystem, "allowWrite", list, f"{rel}: sandbox.filesystem", [])


def codex_roots_line(folder):
    return f"{CODEX_ROOTS} = [{toml_string(str(folder))}]"


def toml_statements(text):
    """The table headers and key/value pairs of TOML text, read loosely: comments dropped, strings
    as written, a value through its closing bracket; a leading byte order mark dropped."""
    text = text.removeprefix("\ufeff")
    statements, current, depth, i = [], [], 0, 0
    while i < len(text):
        c = text[i]
        string = TOML_STRING.match(text, i) if c in "\"'" else None
        if string:
            current.append(string[0])
            i = string.end()
            continue
        if c == "#":
            end = text.find("\n", i)
            i = end if end >= 0 else len(text)
            continue
        if c == "\n" and depth == 0:
            statements.append("".join(current).strip())
            current = []
        else:
            depth = max(depth + (c in "[{") - (c in "]}"), 0)
            current.append(c)
        i += 1
    statements.append("".join(current).strip())
    return [statement for statement in statements if statement]


def toml_key(text):
    """The parts of a TOML dotted key, quotes dropped."""
    return [part.strip("\"'") for part in TOML_KEY_PART.findall(text)]


def toml_array_strings(value):
    """The strings of the TOML array value opens with, as written, through its closing bracket."""
    found, depth = [], 0
    for token in TOML_ARRAY_TOKEN.finditer(value):
        if token[0] == "[":
            depth += 1
        elif token[0] == "]":
            depth -= 1
            if depth <= 0:
                break
        elif depth == 1:
            found.append(token[0])
    return found


def codex_roots(text):
    """The writable_roots arrays of the sandbox_workspace_write table of the Codex config text, each
    the list of its strings as written: under the [sandbox_workspace_write] header, or as a dotted
    key or an inline table of the top level."""
    table, arrays = [], []
    for statement in toml_statements(text):
        if statement.startswith("["):
            table = None if statement.startswith("[[") else toml_key(statement.strip("[] \t"))
            continue
        pair = TOML_PAIR.fullmatch(statement)
        if table is None or not pair:
            continue
        key, value = table + toml_key(pair[1]), pair[2]
        if key == [CODEX_TABLE, CODEX_ROOTS]:
            arrays.append(toml_array_strings(value))
        elif key == [CODEX_TABLE] and value.startswith("{"):
            roots = inline_roots(value)
            if roots is not None:
                arrays.append(toml_array_strings(roots))
    return arrays


def inline_roots(value):
    """The value of the writable_roots key of the inline table value opens with, through the
    table's end; None where the table holds no such key of its own."""
    depth = 0
    for token in CODEX_INLINE_TOKEN.finditer(value):
        opens = token[0][0] in "[{"
        if token["roots"] is not None and depth + opens == 1:
            return value[token.end():]
        depth += 1 if opens else -1 if token[0] in "]}" else 0
    return None


def codex_holds(text, folder):
    """A writable_roots array of the Codex config text's sandbox_workspace_write table holds folder
    as a TOML string."""
    spellings = (toml_string(str(folder)), f"'{folder}'")
    return any(s in array for array in codex_roots(text) for s in spellings)


def json_text(data, before):
    """data as JSON, indented as the text before was, else by two spaces."""
    indent = re.search(r"\n([ \t]+)\S", before or "")
    return json.dumps(data, indent=indent.group(1) if indent else 2, ensure_ascii=False) + "\n"


def read_json(path, rel):
    """(text, its JSON object) of the file at path; ("", {}) where it is missing."""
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


# --- the writer --------------------------------------------------------------------------


class Harness:
    """The harness of the workspace at root, linking the kit tree tree.

    dry      writes nothing; stale names each piece a write would change
    changed  the paths written or removed, relative to root
    stale    each piece missing or differing, with how
    notes    each entry left out, with why
    """

    def __init__(self, workspace, tree, dry=False):
        self.workspace, self.tree, self.dry = workspace, Path(tree), dry
        self.root = Path(workspace.root)
        self.changed, self.stale, self.notes = [], [], []

    def remove(self, path):
        """Unlinks path, a link or a Codex agent the harness wrote."""
        rel = self.rel(path)
        if self.dry:
            self.stale.append(f"{rel} is stale; the harness removes it")
        else:
            path.unlink()
        self.changed.append(rel)

    def link(self, path, value):
        """Links path to value; a dry run names the link in place or its absence."""
        rel = self.rel(path)
        if self.dry:
            self.stale.append(f"{rel} points at {os.readlink(path)}; the harness links it to {value}"
                              if path.is_symlink() else f"{rel} is missing; the harness links it to {value}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(value, path)
        self.changed.append(rel)

    def primaries(self):
        """(repo, its primary checkout) of each repo whose primary checkout is in place."""
        for repo in self.workspace.repos:
            primary = layout.path(self.workspace, repo)
            if (primary / ".git").exists():
                yield repo, primary

    def rel(self, path):
        return Path(os.path.relpath(path, self.root)).as_posix()

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    def writable(self, path):
        """path and each folder above it up to the root is no link; notes the first link found."""
        for at in [path, *path.parents]:
            if at == self.root:
                return True
            if at.is_symlink():
                self.note(f"{self.rel(at)} is a link; the harness leaves it as it is")
                return False
        return True

    def write_file(self, path, text, executable=False):
        """Writes text to path where it differs, writing through no link; executable: mode 755."""
        if not self.writable(path):
            return
        same = path.is_file() and path.read_bytes() == text.encode()
        if same and (not executable or os.access(path, os.X_OK)):
            return
        if self.dry:
            state = "lacks its executable mode" if same else "differs from what the harness writes" if path.is_file() \
                else "is missing"
            self.stale.append(f"{self.rel(path)} {state}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not same:
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
            if executable:
                path.chmod(0o755)
        self.changed.append(self.rel(path))

    def target(self, link):
        """The parts of link's target relative to the root, read lexically; None outside it."""
        target = os.path.normpath(link.parent / os.readlink(link))
        rel = os.path.relpath(target, self.root)
        return None if rel == ".." or rel.startswith(f"..{os.sep}") else tuple(Path(rel).parts)

    def owned(self, link, rel, key):
        """link, an entry of the harness folder rel, is one the harness writes: to the kit's entry
        key/<name> in a version folder or a primary checkout, to a primary's own rel/<name>, or
        to the checkout-level kit copy's .epicycle/key/<name>."""
        if not link.is_symlink():
            return False
        parts, name = self.target(link), link.name
        if parts is None:
            return False
        if key and (parts == (layout.VERSIONS, key, name) or
                    (len(parts) == 4 and parts[0] == layout.VERSIONS and parts[2:] == (key, name))):
            return True
        for _, primary in self.primaries():
            base = Path(os.path.relpath(primary, self.root)).parts
            if parts == base + tuple(rel.split("/")) + (name,) or (key and parts == base + (key, name)):
                return True
        return False

    def folder(self, rel, key=None):
        """The harness folder rel, None where a link or file holds its place, noted; the
        checkout-level kit copy's folder link, .epicycle/<key>, gives way."""
        folder = self.root / rel
        for at in (folder.parent, folder):
            if at == self.root:
                continue
            if at == folder and at.is_symlink() and key and self.target(at) == (layout.VERSIONS, key):
                if self.dry:
                    self.stale.append(f"{self.rel(at)} links the checkout's kit copy; the harness makes it a folder")
                    return None
                at.unlink()
                self.changed.append(self.rel(at))
            if at.is_symlink() or (at.exists() and not at.is_dir()):
                self.note(f"{self.rel(at)} is a {'link' if at.is_symlink() else 'file'}; the harness leaves it "
                          "as it is and writes nothing under it")
                return None
        return folder

    # --- links

    def kit_names(self, key, suffix):
        """The names of the kit tree's skills (skills/<name>/SKILL.md) or agents (agents/<name>.md)."""
        folder = self.tree / key
        if not folder.is_dir():
            return []
        if key == "skills":
            return sorted(f.name for f in folder.iterdir() if (f / "SKILL.md").is_file())
        return sorted(f.name for f in folder.iterdir() if f.suffix == suffix and f.is_file())

    def repo_entries(self, rel, wanted, kit, keep):
        """Adds to wanted a link to each repo's own entry of its primary's folder rel, a name two
        repos share and a name kit takes left out; keep(path) tells a repo's own entry."""
        found = {}
        for repo, primary in self.primaries():
            folder = primary / rel
            if folder.is_dir() and not folder.is_symlink():
                for entry in sorted(folder.iterdir()):
                    if keep(entry):
                        found.setdefault(entry.name, []).append((repo, entry))
        for name, holders in sorted(found.items()):
            if len(holders) > 1:
                self.notes.append(f"{rel}/{name} is left out: the repos {', '.join(r for r, _ in holders)} each "
                                  "hold one")
            elif name in kit:
                self.notes.append(f"{rel}/{name} of the repo {holders[0][0]} is left out: the kit's takes the name")
            else:
                wanted[name] = ("link", self.rel(holders[0][1]))

    def place(self, rel, key, wanted):
        """Makes the folder rel hold wanted, name -> ("link", target relative to the root) or
        ("file", text): removes the harness's other entries and keeps the user's own."""
        folder = self.folder(rel, key)
        if folder is None:
            return
        wanted = {name: (kind, os.path.relpath(self.root / value, folder) if kind == "link" else value)
                  for name, (kind, value) in wanted.items()}
        replaced = set()  # names of a dry run's links pointing elsewhere
        if folder.is_dir():
            for entry in sorted(folder.iterdir()):
                if self.owned(entry, rel, key):
                    if wanted.get(entry.name) != ("link", os.readlink(entry)):
                        if self.dry and entry.name in wanted:
                            replaced.add(entry.name)
                        else:
                            self.remove(entry)
                elif is_kit_codex_agent(entry) and entry.name not in wanted:
                    self.remove(entry)
        for name, (kind, value) in sorted(wanted.items()):
            path = folder / name
            if kind == "link" and path.is_symlink() and os.readlink(path) == value:
                continue
            if kind == "file" and is_kit_codex_agent(path):
                self.write_file(path, value)
                continue
            if (path.exists() or path.is_symlink()) and name not in replaced:
                self.note(f"{rel}/{name} is the workspace's own and stays; the harness leaves out its own")
                continue
            if kind == "link":
                self.link(path, value)
            else:
                self.write_file(path, value)

    def links(self):
        for rel, (key, suffix) in LINKS.items():
            kit = {name: ("link", self.rel(self.tree / key / name)) for name in self.kit_names(key, suffix)}
            wanted = dict(kit)
            self.repo_entries(rel, wanted, kit, lambda entry: not (
                entry.is_symlink() and os.readlink(entry).startswith(CHECKOUT_LINK)))
            self.place(rel, key, wanted)

    def codex_agents(self):
        wanted = {}
        source = self.rel(self.tree)
        for name in self.kit_names("agents", ".md"):
            path = self.tree / "agents" / name
            try:
                text = None if path.is_symlink() else path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                text = None
            wanted[f"{path.stem}.toml"] = ("file", codex_agent(f"agents/{name}", text, f"{source}/agents/{name}"))
        kit = dict(wanted)
        self.repo_entries(CODEX_AGENTS, wanted, kit, lambda entry: entry.suffix == ".toml"
                          and not is_kit_codex_agent(entry))
        self.place(CODEX_AGENTS, None, wanted)

    # --- AGENTS.md and CLAUDE.md

    def holds_conventions(self):
        """Some repo's primary AGENTS.md holds the conventions block; one failing to read holds none."""
        for _, primary in self.primaries():
            try:
                found = check.find_blocks(AGENTS_MD, check.read_lines(primary, AGENTS_MD))
            except config.ConfigError:
                continue
            if any(block.name == check.CONVENTIONS for block in found):
                return True
        return False

    def block_text(self, held):
        """The workspace block: the kit's text, then an import of the kit tree's conventions block
        where no repo's primary AGENTS.md holds it, then of each repo's primary AGENTS.md, present
        or not; the imports held, those the user's text holds, left out."""
        source = self.tree / "blocks" / f"{BLOCK}.md"
        text = (source if source.is_file() else KIT / "blocks" / f"{BLOCK}.md").read_text(encoding="utf-8")
        conventions = self.tree / "blocks" / f"{check.CONVENTIONS}.md"
        imports = [f"@{self.rel(conventions)}"] if conventions.is_file() and not self.holds_conventions() else []
        imports += [f"@{self.rel(layout.path(self.workspace, repo) / AGENTS_MD)}" for repo in self.workspace.repos]
        imports = [line for line in imports if line not in held]
        return text.rstrip("\n") + "\n" + ("\n" + "\n".join(imports) + "\n" if imports else "")

    def agents_md(self):
        path = self.root / AGENTS_MD
        if not self.writable(path):
            return
        lines = check.read_lines(self.root, AGENTS_MD)
        found = [b for b in check.find_blocks(AGENTS_MD, lines) if b.name == BLOCK]
        inside = {i for b in found for i in range(b.start, b.end + 1)}
        held = {word for i, line in check.outside_code(lines) if i not in inside for word in line.split()}
        text = self.block_text(held)
        if not found:
            lines = check.with_block(lines, BLOCK, text)
        else:
            newline = "\r\n" if lines[found[0].start].endswith("\r\n") else "\n"
            content = [line + newline for line in text.rstrip("\n").split("\n")]
            for block in reversed(found):
                lines = lines[:block.start + 1] + content + lines[block.end:]
        self.write_file(path, "".join(lines))

    def claude_md(self):
        path = self.root / CLAUDE_MD
        if not path.exists() and not path.is_symlink():
            return self.write_file(path, f"@{AGENTS_MD}\n")
        if path.resolve() == (self.root / AGENTS_MD).resolve() or not self.writable(path):
            return
        lines = check.read_lines(self.root, CLAUDE_MD)
        if any(check.AGENTS_IMPORT.search(line) for _, line in check.outside_code(lines)):
            return
        text = "".join(lines)
        self.write_file(path, text + ("" if not text or text.endswith("\n") else "\n")
                        + ("\n" if text.strip() else "") + f"@{AGENTS_MD}\n")

    # --- settings

    def gh_shim(self):
        if self.folder(str(Path(GH_SHIM).parent)) is not None:
            self.write_file(self.root / GH_SHIM, GH_SHIM_TEXT.format(lib=f"{self.rel(self.tree)}/lib"), executable=True)

    def settings(self):
        for rel, claude in ((CLAUDE_SETTINGS, True), (CODEX_HOOKS, False)):
            path = self.root / rel
            if self.folder(str(Path(rel).parent)) is None or not self.writable(path):
                continue
            text, data = read_json(path, rel)
            data = with_guard(data, rel, claude)
            if self.dry and text:
                self.stale += [f"{rel} {gap}" for gap in settings_gaps(json.loads(text), claude)]
            elif not text or json.loads(text) != data:
                self.write_file(path, json_text(data, text))

    def sandbox(self):
        """The lock folder, created, and its entry in Claude's and Codex's sandbox settings."""
        folder = lock_folder()
        if not self.dry:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                self.note(f"cannot create the lock folder {folder}: {error.strerror or error}; create it")
        path = self.root / CLAUDE_SETTINGS
        if self.folder(str(Path(CLAUDE_SETTINGS).parent)) is not None and self.writable(path):
            text, data = read_json(path, CLAUDE_SETTINGS)
            allowed = allow_writes(data, CLAUDE_SETTINGS)
            if str(folder) not in allowed:
                allowed.append(str(folder))
                if self.dry:
                    if text:
                        self.stale.append(f"{CLAUDE_SETTINGS} lacks the sandbox.filesystem.allowWrite entry {folder}")
                else:
                    self.write_file(path, json_text(data, text))
        path = self.root / CODEX_CONFIG
        if self.folder(str(Path(CODEX_CONFIG).parent)) is None or not self.writable(path):
            return
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        except (OSError, UnicodeDecodeError) as error:
            raise Failure(f"{CODEX_CONFIG} is no text file epc can read: {error}")
        if any(CODEX_TABLE in line for line in text.splitlines()):
            if not codex_holds(text, folder):
                add = (f"`{toml_string(str(folder))}` to its {CODEX_ROOTS}" if codex_roots(text)
                       else f"to {CODEX_TABLE} `{codex_roots_line(folder)}`")
                self.note(f"{CODEX_CONFIG} names {CODEX_TABLE} and lacks the lock folder in its {CODEX_ROOTS}; "
                          f"the harness leaves it as it is: add {add}")
            return
        table = f"[{CODEX_TABLE}]\n{codex_roots_line(folder)}\n"
        if self.dry and path.is_file():
            self.stale.append(f"{CODEX_CONFIG} lacks the table [{CODEX_TABLE}] holding the lock folder {folder} in "
                              f"{CODEX_ROOTS}")
            return
        self.write_file(path, text + ("\n" if text and not text.endswith("\n") else "") + ("\n" if text.strip() else "")
                        + table)

    def ignores(self):
        for rel in IGNORES:
            path = self.root / rel
            if not self.writable(path):
                continue
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            if any(line.strip() in (".tasks", ".tasks/", "/.tasks", "/.tasks/") for line in text.splitlines()):
                continue
            self.write_file(path, text + ("\n" if text and not text.endswith("\n") else "") + IGNORED + "\n")

    def vscode(self):
        path = self.root / VSCODE_SETTINGS
        if self.folder(".vscode") is None or not self.writable(path):
            return
        try:
            text, data = read_json(path, VSCODE_SETTINGS)
        except Failure as error:
            self.notes.append(f"{error}; set git.repositoryScanIgnoredFolders to skip .tasks there by hand")
            return
        data.setdefault("git.autoRepositoryDetection", "subFolders")
        if not isinstance(data.get("git.repositoryScanMaxDepth"), int) or data["git.repositoryScanMaxDepth"] < SCAN_DEPTH:
            data["git.repositoryScanMaxDepth"] = SCAN_DEPTH
        ignored = data.setdefault("git.repositoryScanIgnoredFolders", ["node_modules"])
        if isinstance(ignored, list) and ".tasks" not in ignored:
            ignored.append(".tasks")
        if not text or json.loads(text) != data:
            self.write_file(path, json_text(data, text))

    def write(self):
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


def kit_tree(workspace):
    """The kit tree the workspace pins (launcher.pinned_tree)."""
    try:
        return launcher.pinned_tree(workspace)
    except launcher.Failure as error:
        raise Failure(str(error)) from None


def write(workspace):
    """Writes the harness of workspace; prints what changed and each entry left out."""
    workspace = layout.Workspace(Path(workspace.root).resolve(), workspace.repos, workspace.version, workspace.commit)
    done = Harness(workspace, kit_tree(workspace)).write()
    for note in done.notes:
        print(f"epc: {note}")
    folders = (*LINKS, CODEX_AGENTS)
    shown = {next((f for f in folders if rel.startswith(f"{f}/")), rel) for rel in done.changed}
    if shown:
        print(f"epc: wrote the harness at {done.root}: {', '.join(sorted(shown))}")
    return done
