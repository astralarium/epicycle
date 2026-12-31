"""What the test modules share: the environment, the commands and the files of their fixtures."""

from __future__ import annotations

import atexit
import compileall
import contextlib
import datetime
import functools
import io
import json
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

if "KIT_TEST_RUN" not in os.environ:
    sys.exit("tests/kit.py: not started by the runner; run `tests/run-tests <module>`")

from hoststub import HOOKLESS
from hoststub import HostStub
from hoststub import Json
from hoststub import Reply

from epicycle import agent
from epicycle import cli
from epicycle import config
from epicycle import environment
from epicycle import harness
from epicycle import hooks
from epicycle import launcher
from epicycle import layout
from epicycle import lock
from epicycle import provider

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"

# The epc the fixture repos' git hooks reach: this checkout's.
KIT_BIN = ROOT / "tests" / "bin"


@functools.cache
def tmp() -> Path:
    """One folder of this process, made at the first call and removed when the process ends."""
    folder = Path(tempfile.mkdtemp(prefix="epicycle-test.")).resolve()
    atexit.register(shutil.rmtree, folder, True)
    return folder


def empty(name: str) -> str:
    folder = tmp() / name
    folder.mkdir()
    return str(folder)


# The environment of a test's processes: the job's, with an address where nothing listens,
# config folders of this process and the checkout's epc.
ENV = dict(
    os.environ,
    EPICYCLE_GITHUB_API="http://127.0.0.1:9",
    XDG_CONFIG_HOME=empty("config"),
    CLAUDE_CONFIG_DIR=empty("claude"),
    GIT_AUTHOR_NAME="test",
    GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test",
    GIT_COMMITTER_EMAIL="test@example.invalid",
    PATH=os.pathsep.join((str(KIT_BIN), os.environ.get("PATH", os.defpath))),
)


def epc_env(env: Mapping[str, str]) -> dict[str, str]:
    path = env.get("PATH", os.defpath).split(os.pathsep)
    return dict(
        env, PATH=os.pathsep.join([str(KIT_BIN), *(path[1:] if path[0] == str(KIT_BIN) else path)])
    )


def run(
    *args: object,
    cwd: str | Path,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True, input=input
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return result


def guard_input(command: str, cwd: str | Path) -> str:
    """What Claude Code gives `epc guard` for command run in cwd: its recorded payload."""
    data = json.loads((FIXTURES / "guard" / "claude-pretooluse.json").read_text())
    data["cwd"] = str(cwd)
    data["tool_input"]["command"] = command
    return json.dumps(data)


def git(*args: object, cwd: str | Path) -> str:
    return run("git", *args, cwd=cwd).stdout.strip()


def epc_branch(primary: str | Path, branch: str, at: str = "HEAD") -> None:
    """A local branch at the commit at that holds a start commit, as add leaves one."""
    git("branch", "-q", branch, at, cwd=primary)
    start = git("rev-parse", f"refs/heads/{branch}", cwd=primary)
    git("config", f"branch.{branch}.epicycleStart", start, cwd=primary)


def git_reporting(folder: Path, env: Mapping[str, str], version: str = "2.53.0") -> dict[str, str]:
    """env with a git first on PATH, in folder, that reports version and hands every other
    command to the git env finds.
    """
    real = shutil.which("git", path=env["PATH"])
    assert real is not None
    folder.mkdir(parents=True, exist_ok=True)
    fake = folder / "git"
    fake.write_text(
        f'#!/bin/sh\nif [ "$*" = --version ]; then echo "git version {version}"; exit 0; fi\n'
        f'exec {shlex.quote(real)} "$@"\n'
    )
    fake.chmod(0o755)
    return dict(env, PATH=f"{folder}{os.pathsep}{env['PATH']}")


def tree(path: str | Path) -> dict[str, tuple[bool, bool, bytes]]:
    """{relative path: (is link, executable, bytes)} for every file under path, bytecode aside."""
    out = {}
    for item in sorted(Path(path).rglob("*")):
        if "__pycache__" in item.parts or (item.is_dir() and not item.is_symlink()):
            continue
        rel = item.relative_to(path).as_posix()
        if item.is_symlink():
            out[rel] = (True, False, os.readlink(item).encode())
        else:
            out[rel] = (False, bool(item.stat().st_mode & 0o100), item.read_bytes())
    return out


def copy_tree(source: Path, target: Path) -> None:
    """Copies the folder source into target, links as links and modes kept.
    Leaves bytecode out: it names the folder it was compiled in.
    """
    shutil.copytree(
        source,
        target,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__"),
        dirs_exist_ok=True,
    )


def contents(*folders: Path) -> Iterator[tuple[Path, bytes]]:
    """(path, link target or bytes) of every link and file under folders."""
    for folder in folders:
        for item in folder.rglob("*"):
            if item.is_symlink():
                yield item, os.fsencode(os.readlink(item))
            elif item.is_file():
                yield item, item.read_bytes()


def commit(path: str | Path, message: str) -> None:
    """Commits everything in path, the kit's hooks aside."""
    git("add", "-A", cwd=path)
    git(*HOOKLESS, "commit", "-qm", message, cwd=path)


def write_package(folder: Path, version: str) -> None:
    """The metadata pip leaves in folder beside a package epicycle of version."""
    beside = folder / f"epicycle-{version}.dist-info"
    beside.mkdir()
    (beside / "METADATA").write_text(f"Metadata-Version: 2.1\nName: epicycle\nVersion: {version}\n")


def release_epc(folder: Path, version: str = "v0.10.0", kit: Path = FIXTURES / "kit") -> Path:
    """The bin/epc of this checkout's code as the release version,
    with the skills and agents of kit: in folder, made at the first call.
    Its lib/ is compiled: each start of a test's epc then reads the bytecode."""
    release = folder / version / "epicycle_kit"
    if not release.is_dir():
        for name in ("skills", "agents"):
            copy_tree(kit / name, release / name)
        for name in ("bin", "lib"):
            copy_tree(ROOT / name, release / name)
        write_package(release.parent, version.removeprefix("v"))
        compileall.compile_dir(str(release / "lib"), quiet=2)
    return release / "bin" / "epc"


def write_harness(ws: Path, epc: Path, env: Mapping[str, str]) -> str:
    """Writes the harness of the workspace ws in this process, as epc under env does;
    returns the output."""
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch.object(launcher, "KIT", epc.resolve().parent.parent),
        contextlib.redirect_stdout(io.StringIO()) as printed,
    ):
        harness.write(ws)
    return printed.getvalue()


def workspace(folder: Path, name: str) -> Path:
    config = {"repos": {name: {"remotes": {"origin": f"https://example.invalid/{name}.git"}}}}
    folder.mkdir(parents=True)
    (folder / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
    main = folder / "main" / name
    run("git", "init", "-q", "-b", "main", main, cwd=folder)
    hooks.write_entries(main)
    return main


def restricted_path(directory: Path) -> str:
    directory.mkdir()
    for tool in ("git", "python3", "bash", "sh", "cat", "tr", "dirname", "sleep"):
        found = sys.executable if tool == "python3" else shutil.which(tool, path=ENV.get("PATH"))
        (directory / tool).write_text(f'#!/bin/sh\nexec "{found}" "$@"\n')
        (directory / tool).chmod(0o755)
    return str(directory)


REPO, LIB = "owner/repo", "owner/lib"


def overtaken(
    args: Sequence[str],
    env: Mapping[str, str],
    cwd: Path,
    kind: str,
    name: str,
    act: Callable[[], object],
    epc: Path = ROOT / "bin" / "epc",
) -> subprocess.CompletedProcess[str]:
    """`epc <args>`, started while this process holds name of kind.
    act runs once the command says that it waits for name, ahead of the release."""
    env = epc_env(env)
    with mock.patch.dict(os.environ, env, clear=True), lock.alone(kind, name):
        process = subprocess.Popen(
            [sys.executable, "-B", str(epc), *args],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert process.stderr is not None
        said = process.stderr.readline()
        act()
    out, err = process.communicate(timeout=120)
    assert name in said and "waiting" in said, (said, out, err)
    return subprocess.CompletedProcess(args, process.returncode, out, err)


def overwritten(host: HostStub, repo: str, number: int) -> None:
    """Puts another writer's change under the next body edit, and a newer edit over it."""
    path = f"/repos/{repo}/issues/{number}"

    def change(editor: str, text: str) -> None:
        held = host.answers[path]["body"]
        host.edit(repo, number, editor=editor, body=f"{held}\n{text}")

    def followed(data: Json) -> Reply:
        host.patch(path, data)
        if "body" in data:
            del host.server.patches[path]
            change("third[bot]", "- newer")
        return 200, host.answers[path]

    host.server.patches[path] = followed
    host.between(path, lambda: change("other[bot]", "- peer"))


MINT = "/app/installations/{}/access_tokens"


def agent_cache(env: Mapping[str, str]) -> Path:
    with mock.patch.dict(os.environ, env, clear=True):
        return agent.cache_folder()


T0 = "2026-03-01T12:00:00Z"


def at(minutes: float, start: str = T0) -> str:
    return (
        datetime.datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
        + datetime.timedelta(minutes=minutes)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


# python3's arguments that run the installed epc command from this checkout, ahead of epc's own.
# PYTHONPATH names lib/.
INSTALLED = ("-P", "-c", "import sys; from epicycle import launch; sys.exit(launch())")


# The bin/epc of a checkout, which says so.
STUB = """#!/bin/sh
echo "a working tree's epc"
"""


def checkout(path: Path, *, minimum: str | None = None, kit: bool = False) -> Path:
    """minimum writes an epicycle.json of that minimum version;
    kit gives it an epicycle.json and the stub as bin/epc.
    """
    path.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", path, cwd=path)
    if minimum:
        config = {"minimum_version": minimum, "check": "true"}
        (path / "epicycle.json").write_text(json.dumps(config))
    if kit:
        (path / "bin").mkdir()
        (path / "bin" / "epc").write_text(STUB)
        (path / "bin" / "epc").chmod(0o755)
        (path / "epicycle.json").write_text(json.dumps({"check": "true"}))
    (path / "src").mkdir()
    (path / "src" / "readme").write_text("src\n")
    git("add", "-A", cwd=path)
    git("commit", "-qm", "chore: start", cwd=path)
    return path


def bootstrap_workspace(root: Path, **primary: Any) -> Path:
    """A one-repo workspace at root, holding primary's checkout() options."""
    root.mkdir(parents=True)
    config = {"repos": {"app": {"remotes": {"origin": "https://example.invalid/app.git"}}}}
    (root / "epicycle.json").write_text(json.dumps(config))
    checkout(root / "main" / "app", **primary)
    git(
        "worktree",
        "add",
        "-q",
        "-b",
        "feat/data",
        root / "feat/data" / "app",
        cwd=root / "main" / "app",
    )
    git(
        "worktree",
        "add",
        "-q",
        "-b",
        "task/feat/data/1.1",
        root / ".tasks" / "feat/data" / "1.1" / "app",
        "feat/data",
        cwd=root / "main" / "app",
    )
    return root


TIMEOUT = 60


WAITING = "epc: waiting for the check of "


def records(record: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []


SETUP = 'echo "setup $(pwd -P)" >>"$KIT_TEST_LOG"'


def snapshot(folder: str | Path) -> dict[str, tuple[str | bytes | None, int, int]]:
    """{relative path: (link target or bytes, mode, mtime)}
    of every file and folder under folder."""
    out = {}
    for item in sorted(Path(folder).rglob("*")):
        stat = item.lstat()
        content = (
            os.readlink(item) if item.is_symlink() else None if item.is_dir() else item.read_bytes()
        )
        out[item.relative_to(folder).as_posix()] = (content, stat.st_mode, stat.st_mtime_ns)
    return out


# What snapshot returns, and the same with a mtime left out.
Snapshot = dict[str, tuple[str | bytes | None, int, int]]


Unstamped = dict[str, tuple[str | bytes | None, int, int | None]]


def unstamped(tree: Snapshot, folder: str) -> Unstamped:
    content, mode, _ = tree[folder]
    return dict(tree, **{folder: (content, mode, None)})


def on_terminal(
    command: list[str],
    cwd: str | Path,
    env: Mapping[str, str],
    answer: str | Sequence[str] | None = None,
    merged: bool = False,
) -> tuple[int, str, str]:
    """Returns (exit status, what the terminal shows, stderr).
    answer is typed at each question, one ending "[y/N] ", "): " or "': ";
    a sequence answers one question each, in order.
    merged puts stderr on the terminal too, and returns none."""
    main, terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal if merged else subprocess.PIPE,
        )
    finally:
        os.close(terminal)
    shown = b""
    typed = [answer] if isinstance(answer, str) else list(answer or ())
    try:
        while True:
            ready, _, _ = select.select([main], [], [], 60)
            if not ready:
                process.kill()
                raise AssertionError(f"the terminal showed nothing new within 60s: {shown!r}")
            try:
                chunk = os.read(main, 4096)
            except OSError:  # the terminal closed with the command's exit
                break
            if not chunk:
                break
            shown += chunk
            if typed and shown.endswith((b"[y/N] ", b"): ", b"': ")):
                os.write(main, typed.pop(0).encode())
    finally:
        os.close(main)
    stderr = ""
    if process.stderr is not None:
        stderr = process.stderr.read().decode()
        process.stderr.close()
    return process.wait(60), shown.decode().replace("\r\n", "\n"), stderr


def main_here(
    args: Sequence[str], env: Mapping[str, str], cwd: str | Path
) -> subprocess.CompletedProcess[str]:
    """`epc <args>` run by cli.main in this process with env and cwd."""
    out, err = io.StringIO(), io.StringIO()
    held = os.getcwd()
    os.chdir(cwd)
    try:
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(agent, "REFUSED", []),
            mock.patch.object(provider, "UNSETTLED", []),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = cli.main(list(args))
    finally:
        os.chdir(held)
    return subprocess.CompletedProcess(args, status, out.getvalue(), err.getvalue())


FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "workspace" / "epicycle.json").read_text())


def workspace_config(repos: list[str]) -> dict[str, Any]:
    return dict(FIXTURE, repos={name: FIXTURE["repos"][name] for name in repos})


def write_workspace(root: Path, data: Mapping[str, object]) -> layout.Workspace:
    root.mkdir(parents=True, exist_ok=True)
    (root / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
    return config.load_workspace(root)


def build(root: Path, repos: list[str]) -> layout.Workspace:
    ws = write_workspace(root, workspace_config(repos))
    for repo in repos:
        primary = layout.path(ws, repo)
        primary.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=primary)
        if repo == "app":
            (primary / "epicycle.json").write_text(json.dumps({"check": "make app-check"}))
        (primary / "src").mkdir()
        (primary / "src" / "readme").write_text(f"{repo}\n")
        git("add", "-A", cwd=primary)
        git("commit", "-q", "-m", "chore: start", cwd=primary)
        feature, task = (
            layout.path(ws, repo, "feat/data"),
            layout.path(ws, repo, "feat/data", "1.1"),
        )
        if repo == "lib":
            for peer in (feature, task):
                git(
                    "worktree",
                    "add",
                    "-q",
                    "--detach",
                    "--lock",
                    "--reason",
                    layout.PEER_LOCK,
                    str(peer),
                    "main",
                    cwd=primary,
                )
        else:
            git("worktree", "add", "-q", "-b", "feat/data", str(feature), cwd=primary)
            git(
                "worktree",
                "add",
                "-q",
                "-b",
                "task/feat/data/1.1",
                str(task),
                "feat/data",
                cwd=primary,
            )
    return ws


def off_layout_worktrees(folder: Path) -> dict[str, tuple[Path, Path]]:
    """Returns {shape: (workspace root, linked worktree of app off the layout's places)}."""
    out = {}
    for shape, repos, rel, branch in (
        ("inside the primary", ["app"], "main/app/.wt/in", "feat/in"),
        ("off-layout, one repo", ["app"], "odd/place", "feat/odd"),
        ("under a dot folder", ["app"], ".wts/dot", "fix/dot"),
        ("off-layout, two repos", ["app", "lib"], "fix-b", "fix/b"),
        ("below main/", ["app"], "main/app/wt/app", "feat/wt"),
        ("below main/ in another case", ["app"], "Main/x/app", "feat/up"),
    ):
        ws = build(folder / shape.replace(" ", "-").replace(",", ""), repos)
        worktree = ws.root / rel
        git("worktree", "add", "-q", "-b", branch, str(worktree), cwd=layout.path(ws, "app"))
        out[shape] = (ws.root, worktree)
    return out


TOKEN = environment.Secret("token", "the test")


PROVIDER_REPO = "owner/consumer"


def holds(lines: Sequence[str], *values: str) -> None:
    """Asserts lines is one line, holding each value."""
    assert len(lines) == 1, lines
    missing = [value for value in values if value not in lines[0]]
    assert not missing, f"{missing} not in {lines[0]}"


FINDINGS = (
    "A preamble.\n\n1. defect  lib/x.py:3\nClaim: x breaks.\nEvidence: a test.\n\n"
    "2. suggestion  lib/y.py:1\nClaim: a name.\nEvidence: the line.\n\nDefects: 1, suggestions: 1\n"
)


ISSUE = f"/repos/{REPO}/issues/12"


COMMIT = "0123456789ab"


DOWN = {"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"}


def follow(
    epc: Iterable[object],
    text: str,
    cwd: Path,
    env: Mapping[str, str],
    until: str = "",
    **values: str,
) -> None:
    """Runs each command text prints as a shell in cwd does, up to the one that holds until,
    with values for the placeholders and epc the words that run `epc`."""
    shell = f'epc() {{ {shlex.join(map(str, epc))} "$@"; }}'
    commands = re.findall("`([^`]+)`", text)
    assert commands, text
    for command in commands:
        for name, value in values.items():
            command = command.replace(f"<{name}>", shlex.quote(value))
        run("sh", "-c", f"{shell}; {command}", cwd=cwd, env=env)
        if until and until in command:
            return


def unannounced(stderr: str) -> list[str]:
    """The lines of stderr but those naming a checkout command."""
    return [line for line in stderr.splitlines() if not line.startswith("epc: running checkout.")]
