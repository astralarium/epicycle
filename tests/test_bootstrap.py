"""The installed epc command and the package that holds the kit."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

from hoststub import HostStub
from test_epicycle import ENV
from test_epicycle import ROOT
from test_epicycle import copy_tree
from test_epicycle import git
from test_epicycle import release_epc
from test_epicycle import run
from test_epicycle import write_package

from epicycle import launcher  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import release  # noqa: E402

# python3's arguments that run the installed epc command from this checkout, ahead of epc's own.
# PYTHONPATH names lib/.
INSTALLED = ("-P", "-c", "import sys; from epicycle import launch; sys.exit(launch())")
# A bin/epc that prints the kit it belongs to, the text of the kit's lib/release, and its arguments.
STUB = """#!/bin/sh
printf '%s %s\\n' "$(cat "$(dirname "$0")/../lib/release")" "$*"
"""
# The same for the kit that the installed epc runs in its own process.
SERVE = """

def serve(argv, asks):
    print("installed", *argv)
    return 0
"""
# INSTALLED, naming on stderr each process that it starts.
WATCHED = (
    "import sys; sys.addaudithook(lambda event, _: event in ('subprocess.Popen', 'os.exec', "
    "'os.fork', 'os.posix_spawn', 'os.system') and print('started by', event, file=sys.stderr)); "
    + INSTALLED[-1]
)
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
# The top-level entries of the kit that the package holds.
KIT_ENTRIES = ("bin", "lib", "skills", "agents", "blocks", "LICENSE")
# Distribution -> the oldest version the build-system tables require; None for any.
BUILD_TOOLS = {"build": None, "setuptools": 77, "setuptools-scm": 8}


def copy_tracked_files(source: Path) -> None:
    """Copies each file the kit's checkout tracks, as its working tree holds it."""
    for name in git("ls-files", "-z", cwd=ROOT).split("\0"):
        if name and os.path.lexists(ROOT / name):
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, source / name, follow_symlinks=False)


def missing_build_tools() -> list[str]:
    """The build tools this Python lacks, as `name>=version`."""
    missing = []
    for name, major in BUILD_TOOLS.items():
        try:
            found = int(importlib.metadata.version(name).split(".")[0])
        except (importlib.metadata.PackageNotFoundError, ValueError):
            found = None
        if found is None or (major and found < major):
            missing.append(f"{name}>={major}" if major else name)
    return missing


def build_tools_path() -> str:
    return os.pathsep.join(
        dict.fromkeys(
            str(importlib.metadata.distribution(name).locate_file(""))
            for name in ("setuptools", "setuptools-scm")
        )
    )


TMP: Path


def setUpModule() -> None:
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-bootstrap-test."))


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def add_stub(folder: Path, kit: str) -> None:
    for name in ("bin", "lib"):
        (folder / name).mkdir(exist_ok=True)
    (folder / "bin" / "epc").write_text(STUB)
    (folder / "bin" / "epc").chmod(0o755)
    (folder / "lib" / "release").write_text(f"{kit}\n")


def install(folder: Path) -> Path:
    """The lib/ of an installed package in folder, which prints the commands it serves."""
    copy_tree(ROOT / "lib", folder / "lib")
    with open(folder / "lib" / "epicycle" / "__init__.py", "a") as module:
        module.write(SERVE)
    return folder / "lib"


def checkout(path: Path, *, minimum: str | None = None, kit: str | None = None) -> Path:
    """minimum writes an epicycle.json of that minimum version;
    kit makes it a checkout of the kit, its bin/epc the stub and its lib/release kit.
    """
    path.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", path, cwd=path)
    if minimum:
        config = {"minimum_version": minimum, "check": "true"}
        (path / "epicycle.json").write_text(json.dumps(config))
    if kit:
        add_stub(path, kit)
        (path / "epicycle.json").write_text(json.dumps({"check": "true"}))
    (path / "src").mkdir()
    (path / "src" / "readme").write_text("src\n")
    git("add", "-A", cwd=path)
    git("commit", "-qm", "chore: start", cwd=path)
    return path


def workspace(root: Path, version: str | None = None, **primary: Any) -> Path:
    """A one-repo workspace at root, version its config's, holding primary's checkout() options."""
    root.mkdir(parents=True)
    config = {"repos": {"app": {"remotes": {"origin": "https://example.invalid/app.git"}}}}
    set_config(root, {**config, "version": version} if version else config)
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


def set_config(ws: Path, config: object) -> None:
    (ws / "epicycle.json").write_text(json.dumps(config))


class LauncherTest(unittest.TestCase):
    """The installed epc runs from kit, its lib/."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), PYTHONPATH=str(self.kit()))
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def kit(self) -> Path:
        raise NotImplementedError

    def run_epc(self, *args: object, cwd: str | Path) -> subprocess.CompletedProcess[str]:
        return run(sys.executable, "-B", *INSTALLED, *args, cwd=cwd, env=self.env, check=False)

    def epc(self, *args: object, cwd: str | Path) -> str:
        result = self.run_epc(*args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def refused(self, *args: object, cwd: str | Path) -> str:
        """The one line of a refusal."""
        result = self.run_epc(*args, cwd=cwd)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        return result.stderr


class BootstrapTest(LauncherTest):
    """Each kit is a stub."""

    def kit(self) -> Path:
        return install(self.dir / "installed")

    def test_the_installed_epc_runs_its_own_kit(self) -> None:
        ws = workspace(self.dir / "ws", kit="working tree")
        for cwd in (self.outside, ws, ws / "main" / "app" / "src", ws / "feat/data" / "app"):
            for args in (("doctor", "-v"), ("guard", "--cwd", "."), ("hook", "pre-commit")):
                with self.subTest(cwd=cwd.name, args=args):
                    self.assertEqual(self.epc(*args, cwd=cwd), f"installed {' '.join(args)}\n")

    def test_the_installed_kit_runs_where_the_config_cannot_be_read_or_the_kits_checkout_is_missing(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "main")
        for name, text in (
            ("no checkout of the kit", None),
            ("a release", '{"repos": {"app": {}}, "version": "v0.9.0"}'),
            ("no JSON", "{"),
        ):
            if text:
                (ws / "epicycle.json").write_text(text)
            for args in (("sync",), ("guard",), ("hook", "pre-commit")):
                with self.subTest(name, args=args):
                    self.assertEqual(
                        self.epc(*args, cwd=ws / "main" / "app"), f"installed {' '.join(args)}\n"
                    )

    def test_a_workspace_that_runs_main_runs_each_command_from_the_kits_primary_checkout(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "main", kit="working tree")
        task = ws / ".tasks" / "feat/data" / "1.1" / "app"
        (task / "epicycle.json").unlink()
        (task / "lib" / "release").write_text("task tree\n")
        # A later release's fields change nothing.
        config = json.loads((ws / "epicycle.json").read_text())
        config["repos"]["app"].update(newfield="x")
        set_config(ws, {**config, "future": True})
        for command in (("doctor",), ("convert", "."), ("clone", "url"), ("hook", "pre-commit")):
            for where in (ws, ws / "main" / "app" / "src", task / "src"):
                with self.subTest(command=command[0], where=str(where.relative_to(ws))):
                    self.assertEqual(
                        self.epc(*command, cwd=where), f"working tree {' '.join(command)}\n"
                    )

    def test_the_installed_epc_serves_lock_and_version_in_a_workspace_that_runs_main(self) -> None:
        ws = workspace(self.dir / "ws", "main", kit="working tree")
        for args in (("lock", "--", "true"), ("--version",)):
            with self.subTest(args=args):
                self.assertEqual(self.epc(*args, cwd=ws), f"installed {' '.join(args)}\n")

    def test_in_a_workspace_that_runs_main_a_hook_in_a_checkout_of_the_kit_runs_that_checkouts_own(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "main", kit="kit primary")
        (ws / "feat/data" / "app" / "lib" / "release").write_text("kit feature\n")
        # Listed before the kit, it holds bin/epc and no epicycle.json.
        (checkout(ws / "main" / "tool", kit="look-alike") / "epicycle.json").unlink()
        config = json.loads((ws / "epicycle.json").read_text())
        set_config(ws, {**config, "repos": {"tool": config["repos"]["app"], **config["repos"]}})
        for name, repo in (("beside-kit", "app"), ("beside-tool", "tool")):
            git("worktree", "add", "-q", "-b", name, self.dir / name, cwd=ws / "main" / repo)
            (self.dir / name / "lib" / "release").write_text(f"{name}\n")
        for folder, command, runs in (
            (self.dir / "beside-kit", "hook", "beside-kit"),
            (self.dir / "beside-kit", "doctor", "installed"),
            (self.dir / "beside-tool", "hook", "kit primary"),
            (ws / "main" / "app", "hook", "kit primary"),
            (ws / "feat/data" / "app", "hook", "kit feature"),
            (ws / "feat/data" / "app", "doctor", "kit primary"),
            (ws / "main" / "tool", "hook", "kit primary"),
        ):
            with self.subTest(folder=str(folder.relative_to(self.dir)), command=command):
                self.assertEqual(self.epc(command, cwd=folder / "src"), f"{runs} {command}\n")

    def test_the_epc_command_names_a_kit_it_cannot_run_and_its_guard_blocks(self) -> None:
        ws = workspace(self.dir / "ws", "main", kit="working tree")
        command = ws / "main" / "app" / "bin" / "epc"
        command.chmod(0o644)
        self.assertIn(f"{command}: Permission denied", self.refused("doctor", cwd=ws))
        self.assertEqual(self.run_epc("guard", cwd=ws).returncode, 2)


class InstalledTest(LauncherTest):
    """The installed kit is this checkout's."""

    def kit(self) -> Path:
        return ROOT / "lib"

    def guard(self, ws: Path) -> int:
        """The guard's status for a command that its rules block."""
        app = ws / "main" / "app"
        return self.run_epc("guard", "--cwd", app, "--", "git stash", cwd=ws).returncode

    def test_a_workspace_whose_version_names_a_release_is_refused_and_the_guard_still_blocks(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertRegex(self.refused("sync", cwd=ws), "version .*delete the field")
        self.assertEqual(self.guard(ws), 2)

    def test_the_installed_epc_clones_the_kits_missing_checkout_and_its_guard_blocks_until_then(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws")
        app, kit = self.dir / "app.git", checkout(self.dir / "kit", kit="working tree")
        copy_tree(ROOT / "blocks", kit / "blocks")
        git("add", "-A", cwd=kit)
        git("commit", "-qm", "feat: add the blocks", cwd=kit)
        primary = ws / "main" / "app"
        git("clone", "-q", "--bare", primary, app, cwd=self.dir)
        git("remote", "add", "origin", app, cwd=primary)
        git("fetch", "-q", "origin", cwd=primary)
        git("branch", "-q", "--set-upstream-to", "origin/main", cwd=primary)
        repos = {
            name: {"remotes": {"origin": str(at)}} for name, at in (("app", app), ("kit", kit))
        }
        set_config(ws, {"repos": repos, "version": "main"})
        self.assertEqual(self.guard(ws), 2)
        self.epc("sync", cwd=ws)
        self.assertEqual(self.epc("guard", cwd=ws), "working tree guard\n")

    def test_epc_hook_outside_a_workspace_refuses_naming_epc_setup(self) -> None:
        project = checkout(self.dir / "project", minimum="v0.9.0")
        self.assertIn("run `epc setup`", self.refused("hook", "pre-commit", cwd=project / "src"))

    def test_epc_hook_in_a_linked_worktree_outside_the_workspace_refuses_once_moved_until_git_worktree_repair(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", minimum="v0.9.0")
        moved = self.dir / "moved"
        git("worktree", "add", "-q", "-b", "fix/b", self.dir / "real", cwd=ws / "main" / "app")
        self.epc("hook", "pre-commit", cwd=self.dir / "real" / "src")
        (self.dir / "real").rename(moved)
        self.assertIn("`git worktree repair`", self.refused("hook", "pre-commit", cwd=moved))
        git("worktree", "repair", cwd=moved)
        self.epc("hook", "pre-commit", cwd=moved)

    def test_a_copied_or_forged_git_file_takes_no_workspace(self) -> None:
        ws = workspace(self.dir / "ws", kit="kit primary")
        app = ws / "main" / "app"
        real = self.dir / "real"
        git("worktree", "add", "-q", "-b", "fix/b", real, cwd=app)
        self.assertIsNotNone(launcher.hook_place(real))
        admin = app / ".git" / "worktrees" / "real"

        def stranger(name: str) -> Path:
            return checkout(self.dir / name, kit="stranger")

        def own_git(name: str) -> Path:
            folder = stranger(name)
            shutil.rmtree(folder / ".git")
            return folder

        copied = own_git("copied")
        shutil.copy(real / ".git", copied / ".git")
        linked = own_git("linked")
        (linked / ".git").symlink_to(real / ".git")
        records = own_git("records")
        (records / ".git").symlink_to(admin)
        # An admin folder of its own, whose commondir is the primary's and which names itself.
        forged = own_git("forged")
        (forged / ".git").write_text("gitdir: admin\n")
        inline = stranger("inline")
        for record, dotgit in ((forged / "admin", forged / ".git"), (inline / ".git", None)):
            record.mkdir(exist_ok=True)
            (record / "commondir").write_text(f"{app / '.git'}\n")
            (record / "gitdir").write_text(f"{dotgit or record}\n")
        for folder in (copied, linked, records, forged, inline):
            with self.subTest(folder.name):
                self.assertIsNone(launcher.hook_place(folder))

    def test_epc_sync_of_a_missing_checkout_that_needs_a_newer_epc_names_the_upgrade(self) -> None:
        epc = release_epc(self.dir)
        source = checkout(self.dir / "app", minimum="v0.10.0")
        run(epc, "clone", source, "--dir", "ws", cwd=self.dir, env=self.env)
        ahead = {"minimum_version": "v0.12.0", "unknown": 1}
        (source / "epicycle.json").write_text(json.dumps(ahead))
        git("commit", "-qam", "chore: use a newer epc", cwd=source)
        shutil.rmtree(self.dir / "ws" / "main" / "app")
        result = run(epc, "sync", cwd=self.dir / "ws", env=self.env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stderr, r"v0\.12\.0\b.*v0\.10\.0.*`pipx upgrade epicycle`")
        self.assertNotIn("epc install", result.stdout + result.stderr)

    def test_an_installed_epc_guard_starts_no_second_process_and_still_fails_closed(self) -> None:
        ws = workspace(self.dir / "ws")
        app = ws / "main" / "app"
        kit = release_epc(self.dir).parent.parent
        guard = kit / "lib" / "epicycle" / "guard.py"
        rules = guard.read_text()
        for name, text, command, status in (
            ("an allowed command", rules, "git status", 0),
            ("a blocked command", rules, "git stash", 2),
            ("a guard module that raises at import", "raise ImportError('gone')\n", "ls", 2),
            ("a guard module that exits", "import sys\nsys.exit(1)\n", "ls", 2),
            ("a guard of another status", "def main(args, stdin):\n    return 1\n", "ls", 2),
        ):
            with self.subTest(name):
                guard.write_text(text)
                result = run(
                    *(sys.executable, "-B", "-P", "-c", WATCHED, "guard", "--cwd", app, "--"),
                    command,
                    cwd=ws,
                    env=dict(self.env, PYTHONPATH=str(kit / "lib")),
                    check=False,
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertNotIn("started by", result.stderr)
                self.assertEqual("fails closed" in result.stderr, text != rules, result.stderr)

    def test_the_guard_in_a_folder_that_is_gone_blocks_and_names_it(self) -> None:
        gone = self.dir / "gone"
        gone.mkdir()
        result = run(
            *("sh", "-c", 'cd "$1" && rmdir "$1" && shift && exec "$@"', "sh", gone),
            *(sys.executable, "-B", *INSTALLED, "guard", "--", "git status"),
            cwd=self.dir,
            env=self.env,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(str(gone), result.stderr)

    def test_after_an_upgrade_each_command_runs_the_new_release_and_asks_for_epc_sync_until_it_has_run(
        self,
    ) -> None:
        older, newer = (release_epc(self.dir, version) for version in ("v0.9.0", "v0.10.0"))
        source, ws = checkout(self.dir / "app"), self.dir / "ws"
        run(older, "clone", source, "--dir", ws, cwd=self.dir, env=self.env)

        def start(epc: Path, *args: object) -> subprocess.CompletedProcess[str]:
            env = dict(self.env, PYTHONPATH=str(epc.parent.parent / "lib"))
            argv = (sys.executable, "-B", *INSTALLED, *args)
            return run(*argv, cwd=ws / "main" / "app", env=env, check=False)

        def asked(epc: Path, *args: object) -> bool:
            result = start(epc, *args)
            lines = [line for line in result.stderr.splitlines() if "`epc sync`" in line]
            self.assertLessEqual(len(lines), 1, result.stderr)
            if lines:
                self.assertEqual(result.stderr.splitlines()[-1:], lines)
                self.assertRegex(lines[0], r"v0\.9\.0\b.*v0\.10\.0\b")
            return bool(lines)

        self.assertFalse(asked(older, "worktree", "list"))
        version = start(newer, "--version")
        self.assertEqual((version.stdout, version.stderr), ("epc 0.10.0\n", ""))
        for args, asks in (
            (("worktree", "list"), True),
            ((), True),
            (("task", "view", "app#1.1"), True),
            (("init", "/dev/null/x"), True),
            (("guard", "--cwd", ws, "--", "ls"), False),
            (("hook", "pre-commit"), False),
            (("lock", "--", "true"), False),
        ):
            with self.subTest(args=args):
                self.assertEqual(asked(newer, *args), asks)
        self.assertFalse(asked(newer, "sync"))
        self.assertFalse(asked(newer, "worktree", "list"))
        self.assertEqual((ws / ".epicycle/kit/release").read_text(), "v0.10.0\n")


class OwnReleaseTest(unittest.TestCase):
    def test_an_installed_wheel_and_a_trial_give_their_release_a_checkout_and_an_install_from_a_commit_none(
        self,
    ) -> None:
        for name, version, own in (
            ("a wheel", "0.3.0", "v0.3.0"),
            ("a trial", "0.3.0rc7", "v0.3.0rc7"),
            ("a commit", "0.3.1.dev4+g1a2b3c4", None),
            ("a checkout", None, None),
        ):
            with self.subTest(name):
                folder = Path(tempfile.mkdtemp(dir=TMP))
                if version:
                    write_package(folder, version)
                self.assertEqual(launcher.own_release(folder / "epicycle_kit"), own)


class ReleaseOrderTest(unittest.TestCase):
    def test_a_trial_of_a_release_comes_after_the_releases_before_it_and_ahead_of_its_own(
        self,
    ) -> None:
        ordered = ["v0.1.9", "v0.2.0rc7", "v0.2.0rc10", "v0.2.0", "v0.2.1rc1", "v0.2.1", "v0.10.0"]
        keys = [launcher.release_key(version) or () for version in ordered]
        self.assertEqual(sorted(reversed(keys)), keys)
        for version in ("v0.2", "0.2.0", "v0.2.0rc", "v0.2.0rc0", "v0.2.0rc07", "v0.2.0-rc7", None):
            with self.subTest(version=version):
                self.assertIsNone(launcher.release_key(version))


class BytecodeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.env = {k: v for k, v in ENV.items() if k != "PYTHONPYCACHEPREFIX"}

    def test_the_kits_epc_writes_bytecode_in_a_package_and_no_file_in_a_checkout(self) -> None:
        for name, checked_out in (("package", False), ("checkout", True)):
            with self.subTest(name):
                kit = self.dir / name
                for folder in ("bin", "lib"):
                    copy_tree(ROOT / folder, kit / folder)
                if checked_out:
                    (kit / ".git").mkdir()
                run(kit / "bin" / "epc", "-h", cwd=self.dir, env=self.env)
                self.assertEqual(list(kit.rglob("__pycache__")) == [], checked_out)

    def library(self) -> Path:
        (self.dir / "lib").mkdir()
        module = self.dir / "lib" / "module.py"
        module.write_text("NAME = 'compiled'\n")
        return module

    def test_a_compiled_library_is_read_under_new_modification_times_and_an_edit_wins_over_it(
        self,
    ) -> None:
        module = self.library()
        with mock.patch.dict(os.environ, self.env, clear=True):
            launcher.compile_library(self.dir)
        os.utime(module, (2_000_000_000, 2_000_000_000))
        command = ("python3", "-B", "-v", "-c", "import module; print(module.NAME)")
        env = dict(self.env, PYTHONPATH=str(module.parent))
        first = run(*command, cwd=self.dir, env=env)
        self.assertEqual(first.stdout, "compiled\n")
        self.assertRegex(first.stderr, rf"code object from '{module.parent}/__pycache__/module\.")
        module.write_text("NAME = 'edited'\n")
        self.assertEqual(run(*command, cwd=self.dir, env=env).stdout, "edited\n")

    def test_a_compile_that_fails_or_finds_no_python3_leaves_the_library_as_it_is(self) -> None:
        module = self.library()
        tools = self.dir / "tools"
        tools.mkdir()
        for name in ("no python3", "a failing one"):
            with self.subTest(name), mock.patch.dict(os.environ, PATH=str(tools)):
                launcher.compile_library(self.dir)
                self.assertEqual(list(module.parent.iterdir()), [module])
            (tools / "python3").write_text("#!/bin/sh\nexit 1\n")
            (tools / "python3").chmod(0o755)


class ReplaceTest(unittest.TestCase):
    def test_replace_keeps_what_was_placed_meanwhile_and_clears_only_the_folders_of_dead_runs(
        self,
    ) -> None:
        for name in ("absent", "damaged"):
            with self.subTest(name):
                place = Path(tempfile.mkdtemp(dir=TMP)) / "kit"
                for left in ("dead", "alive"):
                    (place.parent / f"{launcher.PLACING}{left}").mkdir()
                os.utime(place.parent / f"{launcher.PLACING}dead", (0, 0))
                if name == "damaged":
                    place.mkdir()

                def write(made: Path) -> None:
                    for folder, text in ((made, "ours"), (place, "theirs")):
                        folder.mkdir(exist_ok=True)
                        (folder / "release").write_text(text)

                launcher.replace(place, write, (place / "release").is_file)
                self.assertEqual((place / "release").read_text(), "theirs")
                self.assertEqual(
                    sorted(p.name for p in place.parent.iterdir()),
                    [f"{launcher.PLACING}alive", "kit"],
                )


@unittest.skipUnless(os.environ.get("KIT_PACKAGE_TESTS"), "./check --full runs the package tests")
class PackageTest(unittest.TestCase):
    """The package built once, as the release workflow builds it."""

    VERSION = "1.2.3"
    TRIAL = "1.2.3rc7"

    @classmethod
    def setUpClass(cls) -> None:
        missing = missing_build_tools()
        if missing:
            raise AssertionError(
                "the package tests build with python -m build --no-isolation, which needs "
                f"the build tools in this Python ({sys.executable}): {', '.join(missing)}; "
                "set up a build venv as DEVELOPMENT.md (Tests) says"
            )
        cls.dir = Path(tempfile.mkdtemp(dir=TMP))
        cls.tag = f"v{cls.VERSION}"
        cls.source = cls.dir / "source"
        run("git", "init", "-q", "-b", "main", cls.source, cwd=cls.dir)
        copy_tracked_files(cls.source)
        # The build runs this setup.py, which writes the names of the tokens it gets;
        # the wheel holds it as a module at the root.
        cls.tokens = cls.dir / "tokens"
        (cls.source / "setup.py").write_text(
            "import os\nimport pathlib\n\nimport setuptools\n\n"
            f"held = [name for name in {provider.TOKEN_VARIABLES} if name in os.environ]\n"
            f"pathlib.Path({str(cls.tokens)!r}).write_text(' '.join(held))\n"
            "setuptools.setup()\n"
        )
        git("remote", "add", "origin", "https://github.com/owner/kit.git", cwd=cls.source)
        git("add", "-A", cwd=cls.source)
        git("commit", "-qm", "feat: package", cwd=cls.source)
        git("tag", "-a", "v1.2.2", "-m", "Release v1.2.2", cwd=cls.source)
        git("commit", "-q", "--allow-empty", "-m", "fix: change", cwd=cls.source)
        cls.host = cls.enterClassContext(HostStub())
        cls.host.repo("owner/kit")
        cls.host.commit_pulls("owner/kit", git("rev-parse", "HEAD", cwd=cls.source))
        built = cls.release("--build", "7")
        if built.stdout != f"tag={cls.tag}\nmessage={release.digest(release.NO_BREAKING)}\n":
            raise AssertionError(built.stdout + built.stderr)
        cls.wheel = cls.source / "dist" / f"epicycle-{cls.VERSION}-py3-none-any.whl"
        cls.trial = cls.source / "trial" / f"epicycle-{cls.TRIAL}-py3-none-any.whl"
        cls.venvs = 0

    @classmethod
    def release(cls, *args: object) -> subprocess.CompletedProcess[str]:
        return run(
            *(sys.executable, "-B", "-m", "epicycle.release", *args),
            cwd=cls.source,
            env=dict(
                ENV,
                **{**cls.host.env(), "GITHUB_TOKEN": "token"},
                PYTHONPATH="lib",
                GITHUB_STEP_SUMMARY=str(cls.dir / "summary"),
                GITHUB_REPOSITORY="owner/kit",
                GITHUB_RUN_ID="123",
            ),
            check=False,
        )

    def venv(self, wheel: Path) -> Path:
        type(self).venvs += 1
        path = self.dir / f"venv-{self.venvs}"
        run(sys.executable, "-m", "venv", path, cwd=self.dir)
        self.pip_install(path, wheel)
        return path

    def pip_install(self, venv: Path, wheel: Path) -> None:
        run(
            venv / "bin" / "python",
            "-m",
            "pip",
            "install",
            "-q",
            "--disable-pip-version-check",
            "--no-index",
            wheel,
            cwd=self.dir,
        )

    def installed(self, venv: Path, name: str) -> str:
        return run(
            venv / "bin" / "python",
            "-c",
            f"import importlib.metadata as m; print(m.version({name!r}))",
            cwd=self.dir,
        ).stdout.strip()

    def test_the_wheel_holds_each_tracked_file_of_the_kits_folders_with_its_execute_bit(
        self,
    ) -> None:
        tracked = {
            name: line.startswith("100755")
            for line, name in (
                entry.split("\t")
                for entry in git("ls-files", "-s", "--", *KIT_ENTRIES, cwd=self.source).splitlines()
            )
        }
        for path, version in ((self.wheel, self.VERSION), (self.trial, self.TRIAL)):
            with self.subTest(version=version):
                self.assertEqual(list(path.parent.iterdir()), [path])
                with zipfile.ZipFile(path) as wheel:
                    held = {
                        info.filename.removeprefix("epicycle_kit/"): bool(
                            info.external_attr >> 16 & 0o111
                        )
                        for info in wheel.infolist()
                        if not info.filename.startswith(f"epicycle-{version}.dist-info/")
                    }
                self.assertEqual(held, {**tracked, "setup.py": False})

    def test_the_build_tools_get_no_token(self) -> None:
        self.assertEqual(self.tokens.read_text(), "")

    def test_epc_runs_from_an_installed_wheel(self) -> None:
        venv = self.venv(self.wheel)
        ws = workspace(self.dir / "package", "main", kit="working tree")
        result = run(venv / "bin" / "epc", "doctor", cwd=ws / "main" / "app" / "src", env=ENV)
        self.assertEqual(result.stdout, "working tree doctor\n")
        result = run(venv / "bin" / "epc", "--version", cwd=self.dir, env=ENV)
        self.assertEqual(result.stdout, f"epc {self.VERSION}\n")
        kit = self.epc_module(venv, "epicycle_kit.lib.epicycle").parents[2]
        self.assertIn(venv.resolve(), kit.parents)
        run(kit / "bin" / "epc", "-h", cwd=self.dir, env=ENV)

    def test_the_kits_modules_load_under_one_name(self) -> None:
        loaded = (
            "import sys; from epicycle_kit.lib.epicycle import launch; "
            "sys.argv = ['epc', 'worktree', 'list']; launch(); "
            "print(*(name for name in sys.modules if name.startswith('epicycle_kit.lib.epicycle')))"
        )
        python = self.venv(self.wheel) / "bin" / "python"
        result = run(python, "-c", loaded, cwd=workspace(self.dir / "named"), env=ENV)
        self.assertEqual(result.stdout.splitlines()[-1], "epicycle_kit.lib.epicycle")

    def editable(self) -> tuple[Path, Path]:
        type(self).venvs += 1
        source, venv = self.dir / f"checkout-{self.venvs}", self.dir / f"venv-{self.venvs}"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        copy_tracked_files(source)
        git("add", "-A", cwd=source)
        git("commit", "-qm", "feat: package", cwd=source)
        run(sys.executable, "-m", "venv", venv, cwd=self.dir)
        run(
            venv / "bin" / "python",
            "-m",
            "pip",
            "install",
            "-q",
            "--disable-pip-version-check",
            "--no-build-isolation",
            "--no-index",
            "--no-deps",
            "-e",
            source,
            cwd=self.dir,
            env=dict(ENV, PYTHONPATH=build_tools_path()),
        )
        return source, venv

    def epc_module(self, venv: Path, module: str) -> Path:
        python = (venv / "bin" / "epc").read_text().splitlines()[0][len("#!") :]
        found = run(
            python, "-c", f"import {module} as m; print(m.__file__)", cwd=self.dir, env=ENV
        ).stdout
        return Path(found.strip()).resolve()

    def test_an_editable_install_runs_epc_from_its_checkout_and_follows_an_edit(
        self,
    ) -> None:
        source, venv = self.editable()
        ws = workspace(self.dir / "editable", "main", kit="working tree")
        result = run(venv / "bin" / "epc", "doctor", cwd=ws / "main" / "app" / "src", env=ENV)
        self.assertEqual(result.stdout, "working tree doctor\n")

        def usage() -> str:
            return run(venv / "bin" / "epc", "lock", "-h", cwd=self.dir, env=ENV).stdout

        self.assertTrue(usage().startswith("usage: epc lock "), usage())
        module = source / "lib" / "epicycle" / "lock.py"
        module.write_text(
            module.read_text().replace('SYNOPSIS = "epc lock ', 'SYNOPSIS = "edited epc lock ', 1)
        )
        self.assertTrue(usage().startswith("usage: edited epc lock "), usage())

    def test_an_installed_trial_makes_a_workspace_with_its_skills_and_agents_and_the_release_takes_it_over_once_upgraded(
        self,
    ) -> None:
        venv = self.venv(self.trial)
        epc = venv / "bin" / "epc"
        env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"))
        env["PATH"] = os.pathsep.join((str(epc.parent), env["PATH"]))
        source = checkout(self.dir / "remote" / "app", minimum=f"v{self.TRIAL}")
        run(epc, "clone", source, "--dir", "made", cwd=self.dir, env=env)
        ws = self.dir / "made"

        def linked(version: str) -> None:
            kit = (ws / ".epicycle/kit").resolve()
            self.assertEqual((kit / "release").read_text(), f"{version}\n")
            for folder in ("skills", "agents"):
                for source in (self.source / folder).iterdir():
                    link = ws / ".claude" / folder / source.name
                    self.assertEqual(link.resolve(strict=True), kit / folder / source.name)
            for skill in (self.source / "skills").iterdir():
                self.assertTrue((ws / ".claude/skills" / skill.name / "SKILL.md").is_file())
                self.assertTrue((ws / ".agents/skills" / skill.name / "SKILL.md").is_file())
            for agent in (self.source / "agents").iterdir():
                self.assertTrue((ws / ".codex/agents" / f"{agent.stem}.toml").is_file())

        linked(f"v{self.TRIAL}")
        run(epc, "feature", "start", "feat/x", cwd=ws, env=env)
        commit = ("git", "commit", "-q", "--allow-empty", "-m")
        app = ws / "feat/x" / "app"
        config = app / "epicycle.json"
        passing = config.read_text()
        config.write_text(
            json.dumps({**json.loads(passing), "check": {"commit": "false", "feature": "true"}})
        )
        self.assertNotEqual(
            run(*commit, "feat: a change", cwd=app, env=env, check=False).returncode, 0
        )
        config.write_text(passing)
        run(*commit, "feat: a change", cwd=app, env=env)
        self.pip_install(venv, self.wheel)
        self.assertIn("`epc sync`", run(epc, "worktree", "list", cwd=ws, env=env).stderr)
        run(epc, "sync", cwd=ws, env=env)
        linked(self.tag)
        self.assertEqual(run(epc, "worktree", "list", cwd=ws, env=env).stderr, "")

    def test_the_build_writes_the_versions_and_the_notes_to_the_runs_page(self) -> None:
        self.assertEqual(
            (self.dir / "summary").read_text(),
            release.summary(self.tag, f"v{self.TRIAL}", "No breaking changes.", "owner/kit", "123"),
        )

    def test_the_builds_trial_fails_a_wheel_whose_epc_prints_another_version_and_one_that_checks_no_commit(
        self,
    ) -> None:
        result = self.release("--try", self.wheel)
        self.assertEqual(result.returncode, 0, result.stderr)
        damaged = self.dir / self.wheel.name
        unchecked = b"\n\ndef run(hook: str = '') -> int:\n    return 0\n"
        unversioned = b"\n\ndef print_version() -> int:\n    print('epc 0.0.1')\n    return 0\n"
        for name, added, said in (
            ("lib/epicycle/launcher.py", unversioned, "epc 0.0.1"),
            ("lib/epicycle/check.py", unchecked, "check.commit"),
        ):
            with self.subTest(name):
                with zipfile.ZipFile(self.wheel) as wheel, zipfile.ZipFile(damaged, "w") as packed:
                    for info in wheel.infolist():
                        content = wheel.read(info)
                        if info.filename == f"epicycle_kit/{name}":
                            content += added
                        packed.writestr(info, content)
                result = self.release("--try", damaged)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(said, result.stderr)

    def test_the_release_workflow_tags_from_the_release_environment_and_publishes_from_pypi(
        self,
    ) -> None:
        workflow = WORKFLOW.read_text()
        jobs = re.split(r"^  (\w+):$", workflow.partition("\njobs:\n")[2], flags=re.M)[1:]
        self.assertEqual(
            {
                job: found
                for job, text in zip(jobs[::2], jobs[1::2])
                if (found := re.findall(r"^    environment: (\S+)", text, re.M))
            },
            {"tag": ["release"], "publish": ["pypi"]},
        )
        self.assertEqual(len(re.findall(r"uses: pypa/gh-action-pypi-publish@", workflow)), 1)
        self.assertNotIn("packages-dir", workflow)  # the publish action's default, dist/


if __name__ == "__main__":
    unittest.main()
