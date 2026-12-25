"""epc install and update: a checkout's blocks, pin and shims, or the workspace's pin."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import check as kit_check
from . import config as kit_config
from . import environment
from . import harness
from . import hooks as kit_hooks
from . import launcher
from . import layout
from . import sync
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
from .launcher import release_order
from .launcher import short

KIT = Path(__file__).resolve().parents[2]
CONFIG = kit_config.CONFIG
Failure = kit_config.ConfigError
RELEASE = launcher.RELEASE
COMMIT = launcher.COMMIT
PIN_COMMIT = kit_config.COMMIT.name
MARKER_TEXT = "<!-- epicycle:"
INSTALLER = "bin/epc"

# Set for the bin/epc of the version a checkout or the workspace pins or moves to: install and
# update lay the checkout out or write the workspace's harness, doctor examines only the checkout.
HANDED_OFF = launcher.INSTALLER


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


class Releases(launcher.Releases):
    def __init__(self) -> None:
        super().__init__()
        self.listed = {}  # release -> commit, as listed_releases() last read them

    def listed_releases(self) -> list[str]:
        self.listed = self.tags("refs/tags/v*")
        return list(self.listed)

    def notes(self, versions: list[str]) -> list[tuple[str, str | None]]:
        scratch = Path(tempfile.mkdtemp(prefix="epicycle-notes."))
        try:
            git("init", "-q", "--bare", str(scratch))
            refs = [f"refs/tags/{v}:refs/tags/{v}" for v in versions]
            git("-C", str(scratch), "fetch", "-q", "--depth=1", "--no-tags", self.remote, *refs)
            return tag_messages(scratch, versions)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


def requested_version(version: str | None) -> str | None:
    return f"v{version}" if version and RELEASE.fullmatch(f"v{version}") else version


def newest_release(releases: Releases, listed: list[str]) -> str:
    if not listed:
        raise Failure(f"{releases.shown} has no release (vMAJOR.MINOR.PATCH tag); pass a version")
    return max(listed, key=release_order)


def tag_messages(repository: str | Path, versions: list[str]) -> list[tuple[str, str | None]]:
    """[(version, message)] per tag; message is None for a lightweight tag."""
    run = git(
        "-C",
        str(repository),
        "for-each-ref",
        "--format=%(refname:strip=2)%00%(objecttype)%00%(contents)%00%(contents:signature)%00",
        *[f"refs/tags/{v}" for v in versions],
    )
    fields = run.stdout.decode(errors="replace").split("\0")
    found = {}
    for name, kind, contents, signature in zip(
        fields[0::4], fields[1::4], fields[2::4], fields[3::4]
    ):
        found[name.strip()] = (
            contents[: len(contents) - len(signature)].strip() if kind == "tag" else None
        )
    return [(v, found.get(v)) for v in versions]


def pin_field_problems(config: dict[str, Any], pinned: bool, repo: str | None = None) -> list[str]:
    """repo, for a fix made in a task worktree of it and not where the command ran."""
    install = "run `epc install`" + (f" in a task worktree of {repo}" if repo else "")
    where = f"in a task worktree of {repo}, " if repo else ""
    problems = []
    for key in kit_config.PIN:
        value = config.get(key)
        if value is not None and not isinstance(value, str):
            problems.append(f"{key} must be a string")
        elif pinned and not value:
            problems.append(f"{key} is required; {install}")
    commit = config.get(PIN_COMMIT)
    if isinstance(commit, str) and commit and not COMMIT.fullmatch(commit):
        problems.append(
            f"{PIN_COMMIT} must be a full 40-character commit id; "
            f"{where}delete {PIN_COMMIT}, then run `epc install`"
        )
    return problems


def config_problems(config: object, pinned: bool, repo: str | None = None) -> list[str]:
    if not isinstance(config, dict):
        return ["must be a JSON object"]
    problems = pin_field_problems(config, pinned, repo)
    return problems + kit_config.problems(config)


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


def release_pin(version: object, commit: object) -> list[str | None]:
    """[version, commit], each None unless a non-empty string."""
    return [value if isinstance(value, str) and value else None for value in (version, commit)]


def install(
    directory: Path, version: str | None = None, update: bool = False, in_setup: bool = False
) -> int:
    """in_setup, a call of epc setup's, mutes the no-check warning of the checkout's install."""
    place = checkout_place(directory)
    requested = requested_version(version)
    if place.root is None:
        if environment.INSTALLER.read() == "1":
            return workspace.write_harness(place.workspace.root)
        return workspace.install(place.workspace.root, requested, update)
    done = install_checkout(place, requested, update, in_setup)
    # A primary's AGENTS.md decides the harness's import of the core block.
    if done == 0 and place.kind == "primary" and environment.INSTALLER.read() != "1":
        failed = sync.write_harness(place.workspace)
        if failed:
            raise Failure("; ".join(failed))
    return done


def install_checkout(
    place: layout.Place, requested: str | None, update: bool, in_setup: bool
) -> int:
    root = place.root
    assert root
    text, config = checkout_config(place)
    if place.workspace.version == layout.MAIN:
        if requested:
            raise Failure(
                f"{place.workspace.root / CONFIG} pins {layout.MAIN}, which runs the kit's primary "
                "checkout for every command; install and update take no version here"
            )
        primary = launcher.kit_primary(place.workspace)
        texts = kit_check.kit_blocks(primary)
        return lay_out(root, update, text, config, None, None, texts, in_setup)
    pinned = release_pin(config.get("version"), config.get("commit"))
    releases = Releases()
    from_pin = not requested and not update and bool(pinned[0])
    newest = not requested and (
        update or not (pinned[0] or RELEASE.fullmatch(place.workspace.version or ""))
    )
    problems = pin_field_problems(config, pinned=True) if newest and update else []
    if problems:
        raise Failure("\n".join(f"{CONFIG}: {p}" for p in problems))
    if (from_pin or newest and update) and not RELEASE.fullmatch(pinned[0] or ""):
        raise Failure(
            f"{CONFIG} pins {pinned[0]}, which is no release version (vMAJOR.MINOR.PATCH); "
            "run `epc update <version>`"
        )
    listed = releases.listed_releases() if newest else []
    version = requested or (
        pinned[0]
        if from_pin
        else newest_release(releases, listed)
        if newest
        else place.workspace.version
    )
    assert version is not None  # the last case: the workspace pins a release
    if not RELEASE.fullmatch(version):
        raise Failure(f"{version} is not a release version (vMAJOR.MINOR.PATCH)")
    commit = releases.listed.get(version) or releases.resolve(version)
    if from_pin and pinned[1] and pinned[1] != commit:
        raise Failure(f"{version} points at {short(commit)}, but {CONFIG} pins {short(pinned[1])}")
    notes = None  # [(release, its notes)] since the pin, for update to the newest release
    if newest and update:
        if pinned == [version, commit]:
            print(f"epc: already on the newest release {version} ({short(commit)})")
            update = False  # go on as epc install at this pin
        since, last = release_order(pinned[0]), release_order(version)
        if since > last:
            raise Failure(
                f"{CONFIG} pins {pinned[0]}, past {version}, the newest release of {releases.shown}"
            )
        after = sorted((v for v in listed if since < release_order(v) <= last), key=release_order)
        notes = releases.notes(after) if after else None

    def read_again() -> tuple[str | None, dict[str, Any]]:
        """checkout_config now; refuses a pin that another command moved."""
        text, config = checkout_config(place)
        if not requested or pinned == [version, commit]:
            held = release_pin(config.get("version"), None)[0]
            command = "update" if update else "install"
            workspace.refuse_moved(str(root), pinned[0], held, version, command)
        return text, config

    # The notes name the edits an update needs, so a refused update prints them too.
    try:
        folder = launcher.workspace_release(place.workspace, version, commit, releases)
        if environment.INSTALLER.read() != "1" and not runs_installer(folder):
            # Each version lays the checkout out by its own rules: its schema, its blocks.
            read_again()
            command = folder / INSTALLER
            env = {**environment.copy(), HANDED_OFF: "1"}
            if in_setup:
                env[kit_config.IN_SETUP] = "1"
            sys.stdout.flush()
            return subprocess.run(
                [str(command), "update" if update else "install", version], cwd=root, env=env
            ).returncode
        # A checkout that keeps its pin writes none, so it goes on where nothing locks.
        keeps = pinned == [version, commit]
        alone = harness.alone_where_possible if keeps else harness.alone
        with alone(place.workspace.root):
            text, config = read_again()
            # Until the pin is written, another command may delete the folder: place it again.
            folder = launcher.workspace_release(place.workspace, version, commit, releases)
            texts = kit_check.kit_blocks(folder)
            return lay_out(root, update, text, config, version, commit, texts, in_setup)
    finally:
        if notes and pinned[0]:
            print_notes(pinned[0], notes)


def checkout_config(place: layout.Place) -> tuple[str | None, dict[str, Any]]:
    """Returns (text, config).
    In a task worktree without epicycle.json, text is None and config a starter
    holding the check and checkout of the workspace's entry.
    Refuses an unmanaged repo."""
    assert place.root and place.repo
    if not kit_config.managed(place.workspace, place.repo):
        raise Failure(
            f"{place.repo} is unmanaged; the user runs `{kit_config.MANAGE.format(repo=place.repo)}`"
        )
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


def runs_installer(folder: Path) -> bool:
    return launcher.same_kit(folder, KIT)


def lay_out(
    root: Path,
    update: bool,
    text: str | None,
    config: dict[str, Any],
    version: str | None,
    commit: str | None,
    texts: dict[str, str],
    in_setup: bool,
) -> int:
    """Fills the checkout's blocks from texts, pins it and writes the repo's shims;
    a version of None, the kit's working tree a workspace pinned to main runs, writes no pin."""
    # A pin field missing here is one this run writes.
    problems = config_problems(config, pinned=False)
    if problems:
        raise Failure("\n".join(f"{CONFIG}: {p}" for p in problems))
    edits = {}  # project file, resolved through links -> its new lines
    for rel, lines, found in project_blocks(root):
        unknown = sorted({b.name for b in found if b.name not in texts})
        if unknown:
            raise Failure(
                f"{rel}: kit {version or 'working tree'} has no block " + ", ".join(unknown)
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
    claude_path = (root / CLAUDE_MD).resolve()
    claude = with_claude_import(root, edits.get(claude_path) or read_lines(root, CLAUDE_MD))
    if claude is not None:
        edits[claude_path] = claude
        done.append(
            f"added @{AGENTS_MD} to {CLAUDE_MD}"
            if (root / CLAUDE_MD).exists()
            else f"created {CLAUDE_MD} importing {AGENTS_MD}"
        )
    kit_hooks.write_shims(root)
    for path, lines in edits.items():
        layout.write_whole(path, "".join(lines))
    before = config.get("version")
    if text is None:
        pin = {"version": version, "commit": commit} if version else {}
        layout.write_whole(
            root / CONFIG, json.dumps({**pin, **config}, indent=2, ensure_ascii=False) + "\n"
        )
        print(f"epc: created {CONFIG}")
    elif version is not None and (before, config.get("commit")) != (version, commit):
        assert commit is not None
        layout.write_whole(root / CONFIG, kit_config.pinned_text(text, config, version, commit))
    if version is None:
        print("epc: filled the blocks from the kit's working tree, which this workspace runs")
    else:
        assert commit is not None
        if update and before and config.get("commit"):
            print(
                f"epc: updated {before} ({short(config['commit'])}) to {version} ({short(commit)})"
            )
        else:
            print(f"epc: installed {version} ({short(commit)})")
    for line in done:
        print(f"epc: {line}")
    if config.get("check") is None and not in_setup:
        kit_config.warn_no_check("epc", root.name, True)
    return 0


def print_notes(pin: str, notes: list[tuple[str, str | None]]) -> None:
    """notes is [(release, its notes)]."""
    print(f"epc: release notes since {pin}; make the edits they name:")
    for version, message in notes:
        print(f"{version}:")
        for line in (message or "(a lightweight tag: no notes)").splitlines():
            print(f"  {line}" if line else "")
