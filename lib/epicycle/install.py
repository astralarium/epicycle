"""epc install: a checkout's blocks and minimum version, or the workspace's pin."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from . import check as kit_check
from . import config as kit_config
from . import environment
from . import launcher
from . import layout
from . import workspace
from .check import AGENTS_IMPORT
from .check import AGENTS_MD
from .check import CLAUDE_MD
from .check import CORE
from .check import find_blocks
from .check import is_kit
from .check import outside_code
from .check import read_lines
from .check import words

KIT = Path(__file__).resolve().parents[2]
CONFIG = kit_config.CONFIG
Failure = kit_config.ConfigError
RELEASE = launcher.RELEASE
MARKER_TEXT = "<!-- epicycle:"


def git(
    *args: str, cwd: str | Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env=KIT_ENV)
    if check and run.returncode != 0:
        said = f"git {' '.join(args)}: {run.stderr.decode(errors='replace').strip()}"
        raise Failure(layout.bare_text(said))
    return run


# A hook's git environment names the project's repository; kit commands drop it.
KIT_ENV = kit_config.project_env()


def requested_version(version: str | None) -> str | None:
    return f"v{version}" if version and RELEASE.fullmatch(f"v{version}") else version


def marked_files(root: Path) -> list[str]:
    """Nested consumers' files are excluded."""
    run = git(
        "grep", "-lIz", "--untracked", "-F", "-e", MARKER_TEXT, "--", ".", cwd=root, check=False
    )
    if run.returncode not in (0, 1):
        raise Failure(f"git grep: {run.stderr.decode(errors='replace').strip()}")
    rels = sorted(p for p in run.stdout.decode().split("\0") if p)
    return [
        rel
        for rel in rels
        if not any((root / d / CONFIG).is_file() for d in list(Path(rel).parents)[:-1])
    ]


def project_blocks(root: Path) -> list[tuple[str, list[str], list[kit_check.Block]]]:
    """(rel, lines, blocks) for each file with marked blocks."""
    out = []
    for rel in marked_files(root):
        lines = read_lines(root, rel, "holds a block marker but ")
        found = find_blocks(rel, lines)
        if found:
            out.append((rel, lines, found))
    return out


def filled(lines: list[str], found: list[kit_check.Block], texts: dict[str, str]) -> list[str]:
    """A block whose words already match the kit's keeps the project's formatting."""
    out, at = [], 0
    for block in found:
        out += lines[at : block.start + 1]
        at = block.start + 1
        if words("".join(lines[at : block.end])) != words(texts[block.name]):
            newline = "\r\n" if lines[block.start].endswith("\r\n") else "\n"
            out += kit_check.block_body(texts[block.name], newline)
            at = block.end
    return out + lines[at:]


def with_core(lines: list[str], text: str) -> list[str]:
    return kit_check.with_block(lines, CORE, text)


def checkout_place(directory: Path) -> layout.Place:
    """Refuses outside a workspace and in the kit's own checkout."""
    place = layout.locate(directory)
    root = place.root if place else layout.checkout_root(directory)
    if root is not None and is_kit(root):
        raise Failure(
            "this checkout is the kit: it runs its own working tree; edit its blocks in place, "
            "then run `epc doctor`"
        )
    if place is None:
        raise Failure(launcher.OUTSIDE)
    found = layout.checkout_root(directory, top=place.workspace.root.resolve())
    if found is not None and place.kind is None:
        raise Failure(
            f"{found} is no checkout of the workspace's repos: neither a primary checkout nor a linked "
            "worktree of one; run `epc` in a checkout of the workspace, or at the workspace root outside any "
            "checkout"
        )
    return place


def install(directory: Path, version: str | None = None) -> int:
    place = checkout_place(directory)
    if place.root is None:
        if environment.INSTALLER.read() == "1":
            return workspace.write_harness(place.workspace.root)
        return workspace.install(place.workspace.root, requested_version(version))
    if version:
        raise Failure("takes no version in a checkout; run `epc install`")
    if place.kind == "primary":
        raise Failure(
            f"{place.root} is a primary checkout, which only fast-forwards; run `epc install` in a "
            f"task worktree of {place.repo}"
        )
    release = launcher.own_release()
    if release is None:
        raise Failure(
            "this epc is no release; run `epc install` in a workspace that runs a release"
        )
    text, config = checkout_config(place)
    return lay_out(place.root, text, config, release, kit_check.kit_blocks(KIT))


def checkout_config(place: layout.Place) -> tuple[str | None, dict[str, Any]]:
    """Returns (text, config).
    In a task worktree without epicycle.json, text is None and config a starter
    holding the check and checkout of the workspace's entry."""
    assert place.root
    if (place.root / CONFIG).is_file():
        text, config = kit_config.read(place.root)
        if not isinstance(config, dict):
            raise Failure(f"{CONFIG}: must be a JSON object")
        return text, config
    if place.kind != "task":
        raise Failure(
            f"{place.repo} holds no {CONFIG}; run `epc task start <task>`, then `epc install` in the task "
            "worktree"
        )
    entry = place.workspace.repos.get(place.repo) or {}
    return None, {group: entry[group] for group in kit_config.GROUPS if group in entry}


def with_claude_import(root: Path, lines: list[str]) -> list[str] | None:
    """None where CLAUDE.md imports AGENTS.md, links to it or is not a file."""
    path = root / CLAUDE_MD
    if (path.is_symlink() or path.exists()) and (
        not path.is_file() or path.resolve() == (root / AGENTS_MD).resolve()
    ):
        return None
    if any(AGENTS_IMPORT.search(line) for _, line in outside_code(lines)):
        return None
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    out = list(lines)
    if out and not out[-1].endswith("\n"):
        out[-1] += newline
    if out and out[-1].strip():
        out.append(newline)
    return out + [f"@{AGENTS_MD}{newline}"]


def lay_out(
    root: Path,
    text: str | None,
    config: dict[str, Any],
    release: str,
    texts: dict[str, str],
) -> int:
    """Fills the checkout's blocks from texts, those of release, which becomes the minimum version
    where a block changes or the config has no minimum."""
    problems = kit_config.problems(config)
    if problems:
        raise Failure("\n".join(f"{CONFIG}: {p}" for p in problems))
    edits = {}  # project file, resolved through links -> its new lines
    for rel, lines, found in project_blocks(root):
        unknown = sorted({b.name for b in found if b.name not in texts})
        if unknown:
            raise Failure(
                f"{rel}: kit {release} has no block {', '.join(unknown)}; delete its markers"
            )
        new = filled(lines, found, texts)
        if new != lines:
            edits[(root / rel).resolve()] = new
    done = []  # what install did to AGENTS.md and CLAUDE.md
    if CORE in texts:
        agents_path = (root / AGENTS_MD).resolve()
        agents = edits.get(agents_path) or read_lines(root, AGENTS_MD)
        if not any(b.name == CORE for b in find_blocks(AGENTS_MD, agents)):
            done.append(
                f"added the core block to {AGENTS_MD}"
                if (root / AGENTS_MD).exists()
                else f"created {AGENTS_MD} holding the core block"
            )
            edits[agents_path] = with_core(agents, texts[CORE])
    field = kit_config.MINIMUM.name
    raises = config.get(field) != release and (bool(edits) or config.get(field) is None)
    claude_path = (root / CLAUDE_MD).resolve()
    claude = with_claude_import(root, edits.get(claude_path) or read_lines(root, CLAUDE_MD))
    if claude is not None:
        edits[claude_path] = claude
        done.append(
            f"added @{AGENTS_MD} to {CLAUDE_MD}"
            if (root / CLAUDE_MD).exists()
            else f"created {CLAUDE_MD} importing {AGENTS_MD}"
        )
    for path, lines in edits.items():
        layout.write_whole(path, "".join(lines))
    if text is None:
        starter = {field: release, **config}
        layout.write_whole(root / CONFIG, json.dumps(starter, indent=2, ensure_ascii=False) + "\n")
        print(f"epc: created {CONFIG}")
    elif raises:
        layout.write_whole(root / CONFIG, kit_config.pinned_text(text, config, field, release))
        done.append(f"set {field} of {CONFIG} to {release}")
    print(f"epc: installed {release}")
    for line in done:
        print(f"epc: {line}")
    if config.get("check") is None:
        kit_config.warn_no_check("epc", root.name, root)
    return 0
