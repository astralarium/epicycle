"""bin/epc doctor on a repo's config, and the workspaces that other tests build on."""

from __future__ import annotations

import atexit
import compileall
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from unittest import mock

from hoststub import HOOKLESS
from test_hooks import restricted_path

ROOT = Path(__file__).resolve().parent.parent
EPC = ROOT / "bin" / "epc"
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config as kit_config  # noqa: E402
from epicycle import harness  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import launcher  # noqa: E402

# setUpModule's folder.
TMP: Path

# The epc the fixture repos' git hooks reach: this checkout's.
KIT_BIN = ROOT / "tests" / "bin"


def load_runner() -> ModuleType:
    """tests/run-tests as a module, without the setting it makes for its own process."""
    loader = importlib.machinery.SourceFileLoader("run_tests", str(ROOT / "tests" / "run-tests"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", sys.dont_write_bytecode):
        loader.exec_module(module)
    return module


# The folders XDG_CONFIG_HOME and XDG_CACHE_HOME name in isolated_env, empty at first:
# the tests read no app config and no token cache of the developer.
# CLAUDE_CONFIG_DIR names a third one, in place of the developer's settings of Claude Code.
XDG = Path(tempfile.mkdtemp(prefix="epicycle-xdg."))
atexit.register(shutil.rmtree, XDG, True)
for folder in ("config", "cache", "claude"):
    (XDG / folder).mkdir()
# The folder of a gh without a login, in place of the developer's. It follows KIT_BIN on PATH:
# test_tracking puts KIT_BIN ahead of the stub host's gh.
GH = load_runner().logged_out_gh(str(XDG / "gh"))


def isolated_env(environ: Mapping[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in environ.items()
        if not k.startswith(("GIT_", "EPICYCLE_"))
        and k
        not in (
            "PYTHONDONTWRITEBYTECODE",
            "CLAUDE_PROJECT_DIR",
            "CLAUDECODE",
            "GH_TOKEN",
            "GITHUB_TOKEN",
        )
    }
    env.update(
        # Nothing listens there: a test reaches no GitHub unless it sets its own.
        EPICYCLE_GITHUB_API="http://127.0.0.1:9",
        GIT_CONFIG_GLOBAL=str(GITCONFIG),
        GIT_CONFIG_NOSYSTEM="1",
        XDG_CONFIG_HOME=str(XDG / "config"),
        XDG_CACHE_HOME=str(XDG / "cache"),
        CLAUDE_CONFIG_DIR=str(XDG / "claude"),
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        PATH=os.pathsep.join((str(KIT_BIN), GH, environ.get("PATH", os.defpath))),
    )
    return env


ENV = isolated_env(os.environ)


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


TEMPLATE: Path | None = None


def template() -> Path:
    """The folder holding ws/ and cache/ that a test copies,
    built at the first call under TMP, and again once that is gone.
    Its workspace root holds no harness: a harness names the lock folder of its cache.
    """
    global TEMPLATE
    if TEMPLATE is None or not TEMPLATE.is_dir():
        builder = KitTest()
        builder.dir = TMP.resolve() / "template"
        builder.dir.mkdir()
        builder.env = dict(ENV, EPICYCLE_CACHE=str(builder.dir / "cache"))
        ws = builder.consumer().parent.parent
        for item in ws.iterdir():
            if item.name in ("epicycle.json", "main", ".epicycle"):
                continue
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        TEMPLATE = builder.dir
    return TEMPLATE


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-test."))


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class KitTest(unittest.TestCase):
    # The release whose epc runs the tests' commands.
    release = "v0.9.0"

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"))

    def epc(
        self, cwd: str | Path, *args: object, ok: bool | None = True
    ) -> subprocess.CompletedProcess[str]:
        command = release_epc(TMP, self.release)
        result = run(command, *args, cwd=cwd, env=self.env, check=False)
        if ok is not None:
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def consumer(self) -> Path:
        """The primary checkout of a workspace of one repo, with its harness."""
        path = workspace(self.dir / "ws", "consumer")
        config = {"check": {"commit": "true", "task": "true"}}
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        commit(path, "chore: start")
        self.harness(path)
        return path

    def harness(self, path: Path) -> str:
        """Writes the harness of the workspace of the primary checkout path from the release's kit;
        returns the output."""
        return write_harness(path.parent.parent, release_epc(TMP, self.release), self.env)

    def edit_config(self, path: Path, **fields: object) -> None:
        config = json.loads((path / "epicycle.json").read_text())
        config.update(fields)
        (path / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")


class EpicycleTest(KitTest):
    def test_a_fixture_commit_runs_its_hooks_with_no_epc_on_the_callers_path(self) -> None:
        path = self.consumer()
        self.edit_config(path, check={"commit": "test -f passes"})
        env = isolated_env(dict(os.environ, PATH=restricted_path(self.dir / "path")))
        (path / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=path)
        refused = run("git", "commit", "-qm", "feat: add work", cwd=path, env=env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("pre-commit: the check `test -f passes` failed", refused.stderr)
        (path / "passes").touch()
        run("git", "commit", "-qm", "feat: add work", cwd=path, env=env)

    def test_doctor_names_the_locks_refusal_with_a_cache_that_cannot_be_written(
        self,
    ) -> None:
        blocked = self.dir / "cache-file"
        blocked.write_text("a file where the cache directory would go\n")
        self.env["EPICYCLE_CACHE"] = str(blocked)
        path = self.consumer()
        lock = Path(os.path.realpath(blocked)) / "lock"
        result = self.epc(path, "doctor", ok=False)
        self.assertIn(
            f"epc doctor: failed: the check lock failed: epc: cannot write {lock}: ", result.stderr
        )
        self.assertIn(f"; allow writes to {lock}\n", result.stderr)
        self.assertEqual(result.stderr.count("epc doctor: failed: "), 1)

    def test_doctor_names_a_config_it_cannot_read_or_check_without_a_traceback(self) -> None:
        path = self.consumer()
        for text, named in (
            ("{", "epicycle.json is not valid JSON"),
            ("[]", "epicycle.json must be a JSON object"),
            ('{"minimum_version": 1}', "epicycle.json: minimum_version 1 is not a release version"),
            ('{"checkout": {"setup": ""}}', "epicycle.json: checkout.setup must be a non-empty"),
        ):
            with self.subTest(text=text):
                (path / "epicycle.json").write_text(text)
                result = self.epc(path, "doctor", ok=False)
                self.assertIn(named, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_epc_doctor_names_a_field_outside_the_schema_as_unknown(self) -> None:
        path = self.consumer()
        self.edit_config(path, extra=True)
        stderr = self.epc(path, "doctor", ok=False).stderr
        self.assertIn(
            "epc doctor: failed: main/consumer: epicycle.json: unknown field 'extra'", stderr
        )
        self.assertEqual(stderr.count("epc doctor: failed: "), 1)


class ConfigProblemsTest(unittest.TestCase):
    def test_an_invalid_config_field_is_named(self) -> None:
        cases: tuple[tuple[dict[str, object], str], ...] = (
            (
                {"check": []},
                "check must be a command or an object with [commit], [task] and [feature]",
            ),
            (
                {"check": ""},
                "check must be a command or an object with [commit], [task] and [feature]",
            ),
            (
                {"check": {"skip": "true"}},
                "unknown field 'check.skip'; check has commit, task, feature",
            ),
            ({"checkout": {"setup": ""}}, "checkout.setup must be a non-empty string"),
            (
                {"check": "true", "skils": []},
                "unknown field 'skils'; epicycle.json has minimum_version, check, checkout",
            ),
            (
                {"minimum_version": "0.3.0"},
                "minimum_version '0.3.0' is not a release version (vMAJOR.MINOR.PATCH)",
            ),
        )
        for data, problem in cases:
            with self.subTest(data=data):
                (found,) = kit_config.problems(data)
                self.assertIn(problem, found)

    def test_a_minimum_version_newer_than_the_running_release_is_refused_with_the_upgrade(
        self,
    ) -> None:
        for minimum, own, refused in (
            ("v0.2.9", "v0.3.0", False),
            ("v0.3.0", "v0.3.0", False),
            ("v0.10.0", "v0.9.0", True),
            ("v0.3.0", "v0.3.0rc7", True),
            ("v0.3.0rc7", "v0.3.0", False),
            (None, "v0.3.0", False),
            ("v9.0.0", None, False),
        ):
            data = {"minimum_version": minimum} if minimum else {}
            with (
                self.subTest(minimum=minimum, own=own),
                mock.patch.object(launcher, "own_release", return_value=own),
            ):
                found = kit_config.too_new({**data, "future": 1})
                self.assertEqual(found is not None, refused)
                if found:
                    for named in (
                        str(minimum),
                        str(own),
                        "`pipx install --force epicycle`",
                        "`uv tool install --force epicycle`",
                    ):
                        self.assertIn(named, found)
                    self.assertEqual(kit_config.problems({**data, "future": 1}), [found])


if __name__ == "__main__":
    unittest.main()
