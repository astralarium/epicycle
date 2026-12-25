"""The installed epc command (packaging/epicycle_bootstrap.py) and its package."""

from __future__ import annotations

import importlib.metadata
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from test_epicycle import ENV
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run
from test_layout import off_layout_worktrees

from epicycle import launcher  # noqa: E402

BOOTSTRAP = ROOT / "packaging" / "epicycle_bootstrap.py"
STUB = FIXTURES / "bootstrap" / "epc"
# The Python fixture kit, tagged only v1.0.0: its bin/epc imports each module of its lib/.
BYTECODE_KIT = FIXTURES / "bytecode-kit"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
PACKAGE_FILES = ("pyproject.toml", "MANIFEST.in", "packaging", "lib", "README.md", "LICENSE")
# Kit modules the package ships under lib/: the launcher's, which read the config leniently.
LAUNCHER_MODULES = (
    "epicycle/__init__.py",
    "epicycle/environment.py",
    "epicycle/launcher.py",
    "epicycle/layout.py",
    "epicycle/lock.py",
)
# Distribution -> the oldest version the build-system tables require; None for any.
BUILD_TOOLS = {"build": None, "setuptools": 77, "setuptools-scm": 8}


# The remedy the launcher names for an unrunnable workspace pin.
REPIN = (
    "run `epc --kit <version> install <version>` at the workspace root, naming a release that runs"
)

# Build output that .gitignore ignores; a local build or editable install leaves it.
BUILD_OUTPUT = ("__pycache__", "build", "dist", "*.egg-info")


def copy_package_files(root: Path, source: Path) -> None:
    for name in PACKAGE_FILES:
        if (root / name).is_dir():
            shutil.copytree(
                root / name,
                source / name,
                symlinks=True,
                ignore=shutil.ignore_patterns(*BUILD_OUTPUT),
            )
        else:
            shutil.copy2(root / name, source / name)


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
REMOTE: Path
ARCHIVES: Path
COMMITS: dict[str, str]
PYKIT: Path
PYKIT_REMOTE: Path
PYKIT_ARCHIVES: Path
PYKIT_COMMIT: str
TAG: str


def setUpModule() -> None:
    global TMP, REMOTE, ARCHIVES, COMMITS, PYKIT, PYKIT_REMOTE, PYKIT_ARCHIVES, PYKIT_COMMIT, TAG
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-bootstrap-test."))
    kit = TMP / "kit"
    run("git", "init", "-q", "-b", "main", kit, cwd=TMP)
    (kit / "bin").mkdir()
    (kit / "lib").mkdir()
    shutil.copy2(STUB, kit / "bin" / "epc")
    ARCHIVES = TMP / "archives"
    ARCHIVES.mkdir()
    COMMITS = {}
    for version in ("v0.9.0", "v0.10.0"):
        (kit / "lib" / "release").write_text(f"{version}\n")
        git("add", "-A", cwd=kit)
        git("commit", "-qm", f"feat: kit {version}", cwd=kit)
        git("tag", "-a", version, "-m", f"Release {version}", cwd=kit)
        commit = COMMITS[version] = git("rev-parse", "HEAD", cwd=kit)
        git(
            "archive",
            "--format=tar.gz",
            f"--prefix=epicycle-{commit}/",
            "-o",
            ARCHIVES / f"{commit}.tar.gz",
            commit,
            cwd=kit,
        )
    REMOTE = TMP / "remote.git"
    run("git", "clone", "-q", "--bare", kit, REMOTE, cwd=TMP)
    PYKIT = TMP / "pykit"
    shutil.copytree(BYTECODE_KIT, PYKIT, ignore=shutil.ignore_patterns("__pycache__"))
    run("git", "init", "-q", "-b", "main", PYKIT, cwd=TMP)
    git("add", "-A", cwd=PYKIT)
    git("commit", "-qm", "feat: kit v1.0.0", cwd=PYKIT)
    git("tag", "-a", "v1.0.0", "-m", "Release v1.0.0", cwd=PYKIT)
    PYKIT_COMMIT = git("rev-parse", "HEAD", cwd=PYKIT)
    PYKIT_ARCHIVES = TMP / "pykit-archives"
    PYKIT_ARCHIVES.mkdir()
    git(
        "archive",
        "--format=tar.gz",
        f"--prefix=epicycle-{PYKIT_COMMIT}/",
        "-o",
        PYKIT_ARCHIVES / f"{PYKIT_COMMIT}.tar.gz",
        PYKIT_COMMIT,
        cwd=PYKIT,
    )
    PYKIT_REMOTE = TMP / "pykit.git"
    run("git", "clone", "-q", "--bare", PYKIT, PYKIT_REMOTE, cwd=TMP)
    # The bytecode tag of PATH's python3, which runs a fetched release's bin/epc.
    TAG = run(
        "python3", "-c", "import sys; print(sys.implementation.cache_tag)", cwd=TMP
    ).stdout.strip()


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def checkout(path: Path, *, pin: tuple[str, str] | None = None, kit: str | None = None) -> Path:
    """pin (version, commit) writes its epicycle.json;
    kit makes it a checkout of the kit, its bin/epc the stub and its lib/release kit.
    """
    path.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", path, cwd=path)
    if pin:
        (path / "epicycle.json").write_text(
            json.dumps({"version": pin[0], "commit": pin[1], "check": "true"})
        )
    if kit:
        (path / "bin").mkdir()
        (path / "lib").mkdir()
        shutil.copy2(STUB, path / "bin" / "epc")
        (path / "lib" / "release").write_text(f"{kit}\n")
        (path / "epicycle.json").write_text(json.dumps({"check": "true"}))
    (path / "src").mkdir()
    (path / "src" / "readme").write_text("src\n")
    git("add", "-A", cwd=path)
    git("commit", "-qm", "chore: start", cwd=path)
    return path


def workspace(root: Path, version: str, commit: str | None = None, **primary: Any) -> Path:
    """A one-repo workspace at root pinned at version, holding primary's checkout() options."""
    pin = {"version": version, **({"commit": commit} if commit else {})}
    root.mkdir(parents=True)
    (root / "epicycle.json").write_text(
        json.dumps(
            {
                "repos": {
                    "app": {
                        "remotes": {"origin": "https://example.invalid/app.git"},
                        "managed": True,
                    }
                },
                **pin,
            }
        )
    )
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


class BootstrapTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(REMOTE),
            EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz",
            PYTHONPATH=str(ROOT / "lib"),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def offline(self) -> None:
        self.env.update(
            EPICYCLE_REMOTE=str(self.dir / "absent.git"),
            EPICYCLE_CACHE=str(self.dir / "empty-cache"),
            EPICYCLE_ARCHIVE=f"file://{self.dir}/absent/{{commit}}.tar.gz",
        )

    def run_epc(self, *args: object, cwd: str | Path) -> subprocess.CompletedProcess[str]:
        return run(sys.executable, "-B", BOOTSTRAP, *args, cwd=cwd, env=self.env, check=False)

    def epc(self, *args: object, cwd: str | Path) -> str:
        result = self.run_epc(*args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def refused(self, *args: object, cwd: str | Path) -> str:
        result = self.run_epc(*args, cwd=cwd)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def versions(self, ws: Path) -> list[str]:
        return (
            sorted(p.name for p in (ws / ".epicycle").iterdir())
            if (ws / ".epicycle").exists()
            else []
        )

    def test_the_epc_command_in_a_subfolder_of_a_task_worktree_runs_the_version_the_workspace_pins(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0", COMMITS["v0.9.0"])
        self.assertEqual(
            self.epc("doctor", "-v", cwd=ws / ".tasks" / "feat/data" / "1.1" / "app" / "src"),
            "v0.9.0 doctor -v\n",
        )
        for where in (ws, ws / "main" / "app" / "src", ws / "feat/data" / "app", ws / ".tasks"):
            with self.subTest(where=str(where.relative_to(ws))):
                self.assertEqual(self.epc("worktree", "list", cwd=where), "v0.9.0 worktree list\n")

    def test_epc_guard_h_outside_a_workspace_with_an_empty_cache_runs_the_newest_releases_help(
        self,
    ) -> None:
        for option in ("-h", "--help"):
            with self.subTest(option=option):
                self.assertEqual(
                    self.epc("guard", option, cwd=self.outside), f"v0.10.0 guard {option}\n"
                )

    def test_the_epc_command_fetches_a_pinned_version_missing_from_the_workspace_into_its_version_folder_and_runs_it_again_without_the_network(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertEqual(self.versions(ws), [])
        self.assertEqual(self.epc("doctor", cwd=ws / "main" / "app"), "v0.9.0 doctor\n")
        self.assertEqual(self.versions(ws), ["v0.9.0"])
        self.assertEqual((ws / ".epicycle" / "v0.9.0" / "lib" / "release").read_text(), "v0.9.0\n")
        self.offline()
        self.assertEqual(self.epc("doctor", cwd=ws / "main" / "app"), "v0.9.0 doctor\n")

    def test_the_epc_command_fetches_again_over_a_version_folder_that_lacks_bin_epc(self) -> None:
        linked = self.dir / "linked"
        (linked / "lib").mkdir(parents=True)
        for name, damage in (
            ("a folder of lib/ alone", lambda folder: (folder / "lib").mkdir(parents=True)),
            ("a file", lambda folder: folder.write_text("")),
            ("a dangling link", lambda folder: folder.symlink_to(self.dir / "absent")),
            ("a link", lambda folder: folder.symlink_to(linked)),
        ):
            with self.subTest(name):
                ws = workspace(self.dir / name, "v0.9.0")
                folder = ws / ".epicycle" / "v0.9.0"
                folder.parent.mkdir()
                damage(folder)
                self.assertEqual(self.epc("doctor", cwd=ws), "v0.9.0 doctor\n")
                self.assertTrue((folder / "bin" / "epc").is_file())
                self.assertEqual(self.versions(ws), ["v0.9.0"])
        self.assertTrue((linked / "lib").is_dir())

    def test_a_fetch_keeps_the_version_folder_a_concurrent_run_placed_meanwhile(self) -> None:
        folder = self.dir / "v0.9.0"
        (folder / "lib").mkdir(parents=True)

        def placed(tree: Path) -> None:
            shutil.copytree(tree / "bin", folder / "bin")
            (folder / "theirs").touch()

        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(launcher, "compile_library", placed),
        ):
            launcher.version_folder(folder, "v0.9.0")
        self.assertTrue((folder / "theirs").is_file())
        self.assertEqual([p.name for p in self.dir.glob("*v0.9.0*")], ["v0.9.0"])

    def test_the_epc_command_refuses_a_release_whose_commit_differs_from_the_pins_commit(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0", COMMITS["v0.10.0"])
        stderr = self.refused("doctor", cwd=ws / "main" / "app")
        self.assertEqual(
            stderr,
            f"epc: v0.9.0 points at {COMMITS['v0.9.0'][:12]}, "
            f"but the pin's commit is {COMMITS['v0.10.0'][:12]}; {REPIN}\n",
        )
        self.assertEqual(self.versions(ws), [])

    def test_a_fetch_that_fails_midway_leaves_no_version_folder(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        commit = COMMITS["v0.9.0"]
        served = self.dir / "served"
        served.mkdir()
        whole = (ARCHIVES / f"{commit}.tar.gz").read_bytes()
        (served / f"{commit}.tar.gz").write_bytes(whole[:-30])
        self.env["EPICYCLE_ARCHIVE"] = f"file://{served}/{{commit}}.tar.gz"
        self.assertRegex(
            self.refused("doctor", cwd=ws / "main" / "app"),
            rf"^epc: archive of {commit[:12]} is unreadable",
        )
        self.assertEqual(self.versions(ws), [])
        self.assertFalse((self.dir / "cache" / f"{commit}.tar.gz").exists())
        (served / f"{commit}.tar.gz").write_bytes(whole)
        self.assertEqual(self.epc("doctor", cwd=ws / "main" / "app"), "v0.9.0 doctor\n")

    def test_epc_hook_in_a_checkout_pinned_at_another_version_than_the_workspace_runs_the_checkouts_version(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0", pin=("v0.9.0", COMMITS["v0.9.0"]))
        for where in (
            ws / "main" / "app",
            ws / "feat/data" / "app" / "src",
            ws / ".tasks" / "feat/data" / "1.1" / "app",
        ):
            with self.subTest(where=str(where.relative_to(ws))):
                self.assertEqual(
                    self.epc("hook", "pre-commit", cwd=where), "v0.9.0 hook pre-commit\n"
                )
        self.assertEqual(self.epc("doctor", cwd=ws / "main" / "app"), "v0.10.0 doctor\n")
        self.assertEqual(self.versions(ws), ["v0.10.0", "v0.9.0"])

    def test_epc_hook_in_a_linked_worktree_off_the_layouts_places_runs_the_version_that_worktree_pins(
        self,
    ) -> None:
        ws, worktree = off_layout_worktrees(self.dir)["off-layout, two repos"]
        data = json.loads((ws / "epicycle.json").read_text())
        (ws / "epicycle.json").write_text(json.dumps(dict(data, version="v0.10.0")))
        (worktree / "epicycle.json").write_text(
            json.dumps({"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true"})
        )
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=worktree / "src"), "v0.9.0 hook pre-commit\n"
        )
        self.assertEqual(self.epc("doctor", cwd=worktree), "v0.10.0 doctor\n")

    def test_epc_hook_outside_a_workspace_refuses_without_the_network_naming_epc_setup(
        self,
    ) -> None:
        project = checkout(self.dir / "project", pin=("v0.9.0", COMMITS["v0.9.0"]))
        self.offline()
        self.assertEqual(
            self.refused("hook", "pre-commit", cwd=project / "src"),
            "epc: runs inside a workspace; run `epc setup`\n",
        )

    def test_epc_hook_in_a_linked_worktree_outside_the_workspace_runs_the_version_it_pins_else_the_workspaces(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0")
        beside = self.dir / "beside"
        git("worktree", "add", "-q", "-b", "fix/b", beside, cwd=ws / "main" / "app")
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=beside / "src"), "v0.10.0 hook pre-commit\n"
        )
        (beside / "epicycle.json").write_text(
            json.dumps({"version": "v0.9.0", "commit": COMMITS["v0.9.0"]})
        )
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=beside / "src"), "v0.9.0 hook pre-commit\n"
        )

    def test_epc_hook_in_a_moved_worktree_refuses_until_git_worktree_repair(self) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0")
        moved = self.dir / "moved"
        git("worktree", "add", "-q", "-b", "fix/b", self.dir / "real", cwd=ws / "main" / "app")
        (self.dir / "real").rename(moved)
        self.assertIn("`git worktree repair`", self.refused("hook", "pre-commit", cwd=moved))
        git("worktree", "repair", cwd=moved)
        self.assertEqual(self.epc("hook", "pre-commit", cwd=moved), "v0.10.0 hook pre-commit\n")

    def test_a_copied_or_forged_git_file_takes_no_workspace(self) -> None:
        ws = workspace(self.dir / "ws", "main", kit="kit primary")
        app = ws / "main" / "app"
        real = self.dir / "real"
        git("worktree", "add", "-q", "-b", "fix/b", real, cwd=app)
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
        self.offline()
        for folder in (copied, linked, records, forged, inline):
            with self.subTest(folder.name):
                self.assertEqual(
                    self.refused("hook", "pre-commit", cwd=folder),
                    "epc: runs inside a workspace; run `epc setup`\n",
                )

    def test_a_workspace_field_unknown_to_the_launcher_still_runs_the_pinned_version(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        data = json.loads((ws / "epicycle.json").read_text())
        data["future"] = True
        data["repos"]["app"].update(newfield="x", check={"commit": "true", "lint": "x"})
        (ws / "epicycle.json").write_text(json.dumps(data))
        for command in (("hook", "pre-commit"), ("doctor",)):
            with self.subTest(command=command[0]):
                self.assertEqual(
                    self.epc(*command, cwd=ws / "feat/data" / "app" / "src"),
                    f"v0.9.0 {' '.join(command)}\n",
                )

    def test_the_epc_command_refuses_a_workspace_pin_of_a_commit_without_a_version(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        data = json.loads((ws / "epicycle.json").read_text())
        del data["version"]
        data["commit"] = COMMITS["v0.9.0"]
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.assertEqual(
            self.refused("doctor", cwd=ws),
            f"epc: {ws / 'epicycle.json'} pins a commit and no version; {REPIN}\n",
        )

    def test_epc_hook_in_a_checkout_holding_no_epicycle_json_runs_the_workspaces_version(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=ws / "feat/data" / "app" / "src"),
            "v0.9.0 hook pre-commit\n",
        )

    def test_the_epc_command_in_a_workspace_pinned_to_main_runs_the_primary_checkouts_working_tree_for_every_command_convert_included(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "main", kit="working tree")
        task = ws / ".tasks" / "feat/data" / "1.1" / "app"
        (task / "epicycle.json").unlink()
        (task / "lib" / "release").write_text("task tree\n")
        self.offline()
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=task / "src"), "working tree hook pre-commit\n"
        )
        for command in (
            ("doctor",),
            ("convert", "."),
            ("clone", "url"),
            ("hook", "pre-commit"),
            ("install",),
        ):
            for where in (
                ws,
                ws / "main" / "app" / "src",
                ws / ".tasks" / "feat/data" / "1.1" / "app" / "src",
            ):
                with self.subTest(command=command[0], where=str(where.relative_to(ws))):
                    self.assertEqual(
                        self.epc(*command, cwd=where), f"working tree {' '.join(command)}\n"
                    )
        self.assertEqual(self.versions(ws), [])

    def test_a_checkouts_own_tree_runs_only_a_hook_of_the_kits_repo_in_a_workspace_pinned_to_main(
        self,
    ) -> None:
        on_main = workspace(self.dir / "main-ws", "main", kit="kit primary")
        released = workspace(self.dir / "release-ws", "v0.9.0", kit="kit primary")
        lone = checkout(self.dir / "lone", kit="lone")
        for ws in (on_main, released):
            (ws / "feat/data" / "app" / "lib" / "release").write_text("kit feature\n")
            # Listed before the kit, it holds bin/epc and no epicycle.json.
            (checkout(ws / "main" / "tool", kit="look-alike") / "epicycle.json").unlink()
            config = json.loads((ws / "epicycle.json").read_text())
            config["repos"] = {"tool": config["repos"]["app"], **config["repos"]}
            (ws / "epicycle.json").write_text(json.dumps(config))
        for name, ws, repo in (
            ("main-kit", on_main, "app"),
            ("main-tool", on_main, "tool"),
            ("release-kit", released, "app"),
        ):
            git("worktree", "add", "-q", "-b", name, self.dir / name, cwd=ws / "main" / repo)
            (self.dir / name / "lib" / "release").write_text(f"{name}\n")
        for folder, command, tree in (
            (self.dir / "main-kit", "hook", "main-kit"),
            (self.dir / "main-kit", "doctor", "v0.10.0"),
            (self.dir / "main-tool", "hook", "kit primary"),
            (self.dir / "release-kit", "hook", "v0.9.0"),
            (on_main / "main" / "app", "hook", "kit primary"),
            (on_main / "feat/data" / "app", "hook", "kit feature"),
            (on_main / "feat/data" / "app", "doctor", "kit primary"),
            (on_main / "main" / "tool", "hook", "kit primary"),
            (released / "feat/data" / "app", "hook", "v0.9.0"),
            (released / "main" / "tool", "hook", "v0.9.0"),
            (lone, "doctor", "v0.10.0"),
        ):
            with self.subTest(folder=str(folder.relative_to(self.dir)), command=command):
                self.assertEqual(self.epc(command, cwd=folder / "src"), f"{tree} {command}\n")
        self.assertIn("run `epc setup`", self.refused("hook", cwd=lone))
        with self.subTest("the kit's repo is unmanaged"):
            config = json.loads((on_main / "epicycle.json").read_text())
            config["repos"]["app"]["managed"] = False
            (on_main / "epicycle.json").write_text(json.dumps(config))
            refusal = self.refused("hook", cwd=on_main / "feat/data" / "app")
            self.assertIn("`epc repo manage", refusal)

    def test_the_epc_command_outside_a_workspace_runs_the_newest_release(self) -> None:
        project = checkout(self.dir / "project", pin=("v0.9.0", COMMITS["v0.9.0"]))
        for where in (self.outside, project / "src"):
            with self.subTest(where=where.name):
                self.assertEqual(self.epc("install", "1.0.0", cwd=where), "v0.10.0 install 1.0.0\n")
        self.assertTrue((self.dir / "cache" / COMMITS["v0.10.0"] / "bin" / "epc").is_file())
        # The release folder is cached; a later run reads the remote's tags only.
        self.env["EPICYCLE_ARCHIVE"] = f"file://{self.dir}/absent/{{commit}}.tar.gz"
        self.assertEqual(self.epc("doctor", cwd=self.outside), "v0.10.0 doctor\n")

    def test_outside_a_workspace_with_the_remote_unreachable_the_newest_cached_release_runs_except_for_a_command_that_pins(
        self,
    ) -> None:
        remote = self.dir / "remote.git"
        self.env["EPICYCLE_REMOTE"] = str(remote)
        self.assertIn(str(remote), self.refused("-h", cwd=self.outside))
        shutil.copytree(REMOTE, remote)
        self.epc("doctor", cwd=self.outside)
        shutil.rmtree(remote)
        result = self.run_epc("-h", cwd=self.outside)
        self.assertEqual((result.returncode, result.stdout), (0, "v0.10.0 -h\n"), result.stderr)
        (line,) = result.stderr.splitlines()
        self.assertIn(str(remote), line)
        for command in launcher.NEWEST:
            with self.subTest(command=command):
                self.assertIn(str(remote), self.refused(command, cwd=self.outside))

    def test_epc_version_prints_the_installed_version_and_the_workspaces_pin_without_the_network(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.offline()
        installed, pin = self.epc("--version", cwd=ws / "main" / "app").splitlines()
        self.assertRegex(installed, r"\Aepc( \S+|, from .+)\Z")
        self.assertEqual(pin, f"{ws} pins v0.9.0")
        self.assertEqual(self.epc("--version", cwd=self.outside), f"{installed}\n")

    def test_a_path_argument_given_in_a_subfolder_resolves_against_that_subfolder(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        for where in (ws / ".tasks" / "feat/data" / "1.1" / "app" / "src", self.outside):
            with self.subTest(where=where.name):
                self.assertEqual(self.epc("where", "..", cwd=where), f"{where.parent}\n")

    def test_the_epc_command_runs_init_clone_and_convert_from_the_newest_release_inside_a_workspace_too(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertEqual(self.epc("init", cwd=ws), "v0.10.0 init\n")
        self.assertEqual(self.epc("clone", "url", cwd=ws / "main" / "app"), "v0.10.0 clone url\n")
        self.assertEqual(self.epc("convert", cwd=ws), "v0.10.0 convert\n")
        self.assertEqual(self.versions(ws), [])

    def test_epc_setup_runs_the_newest_release_inside_a_workspace_pinned_to_an_older_one(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        for where in (ws, ws / ".tasks" / "feat/data" / "1.1" / "app"):
            with self.subTest(where=where.name):
                self.assertEqual(self.epc("setup", "--plan", cwd=where), "v0.10.0 setup --plan\n")
        self.assertEqual(self.versions(ws), [])

    def test_the_epc_command_with_kit_runs_that_releases_command_inside_a_workspace_too(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0")
        self.assertEqual(
            self.epc("--kit", "0.9.0", "doctor", cwd=ws / "main" / "app"), "v0.9.0 doctor\n"
        )
        self.assertEqual(self.epc("--kit=v0.10.0", "doctor", cwd=self.outside), "v0.10.0 doctor\n")

    def test_the_epc_command_caches_a_download_only_once_it_reads_as_the_commits_archive(
        self,
    ) -> None:
        newest = COMMITS["v0.10.0"]
        served = self.dir / "served"
        served.mkdir()
        self.env["EPICYCLE_ARCHIVE"] = f"file://{served}/{{commit}}.tar.gz"
        cached = self.dir / "cache" / f"{newest}.tar.gz"
        for name, content in (
            ("a web page", b"<html>portal</html>"),
            ("another commit's archive", (ARCHIVES / f"{COMMITS['v0.9.0']}.tar.gz").read_bytes()),
        ):
            with self.subTest(served=name):
                (served / f"{newest}.tar.gz").write_bytes(content)
                self.assertRegex(
                    self.refused("doctor", cwd=self.outside), r"^epc: archive (of|for) "
                )
                self.assertFalse(cached.exists())
                self.assertFalse((self.dir / "cache" / newest).exists())
        shutil.copy(ARCHIVES / f"{newest}.tar.gz", served)
        self.assertEqual(self.epc("doctor", cwd=self.outside), "v0.10.0 doctor\n")
        self.assertTrue(cached.is_file())

    def test_a_download_the_connection_cuts_off_midway_fails_in_one_line_naming_its_url(
        self,
    ) -> None:
        whole = (ARCHIVES / f"{COMMITS['v0.10.0']}.tar.gz").read_bytes()

        class Cut(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(whole)))
                self.end_headers()
                self.wfile.write(whole[: len(whole) // 2])

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Cut)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        served = f"http://127.0.0.1:{server.server_port}"
        self.env["EPICYCLE_ARCHIVE"] = f"{served}/{{commit}}.tar.gz"
        url = f"{served}/{COMMITS['v0.10.0']}.tar.gz"
        self.assertRegex(
            self.refused("doctor", cwd=self.outside),
            rf"\Aepc: cannot download {re.escape(url)}: IncompleteRead\([^\n]*\n\Z",
        )
        self.assertFalse((self.dir / "cache" / COMMITS["v0.10.0"]).exists())

    def test_the_epc_command_downloads_again_over_a_cached_archive_that_fails_to_read(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        commit = COMMITS["v0.9.0"]
        cached = self.dir / "cache" / f"{commit}.tar.gz"
        cached.parent.mkdir()
        cached.write_bytes(b"<html>portal</html>")
        self.assertEqual(self.epc("doctor", cwd=ws), "v0.9.0 doctor\n")
        self.assertEqual(cached.read_bytes(), (ARCHIVES / f"{commit}.tar.gz").read_bytes())

    def test_the_epc_command_refuses_a_workspace_pin_that_names_no_release(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9")
        self.assertEqual(
            self.refused("doctor", cwd=ws),
            f"epc: 'v0.9' is no release version (vMAJOR.MINOR.PATCH); {REPIN}\n",
        )

    def test_the_epc_command_names_a_kit_it_cannot_run_without_a_traceback(self) -> None:
        ws = workspace(self.dir / "ws", "main", kit="working tree")
        (ws / "main" / "app" / "bin" / "epc").chmod(0o644)
        self.assertEqual(
            self.refused("doctor", cwd=ws),
            f"epc: cannot run {ws / 'main' / 'app' / 'bin' / 'epc'}: Permission denied\n",
        )
        self.assertEqual(self.run_epc("guard", cwd=ws).returncode, 2)


class ReleaseBytecodeTest(unittest.TestCase):
    """A temporary directory per test, served the Python fixture kit's release v1.0.0,
    with PYTHONPYCACHEPREFIX unset."""

    OUTPUT = "v1.0.0 doctor\n"

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(PYKIT_REMOTE),
            EPICYCLE_ARCHIVE=f"file://{PYKIT_ARCHIVES}/{{commit}}.tar.gz",
            PYTHONPATH=str(ROOT / "lib"),
        )
        self.env.pop("PYTHONPYCACHEPREFIX", None)
        self.ws = workspace(self.dir / "ws", "v1.0.0")
        self.folder = self.ws / ".epicycle" / "v1.0.0"

    def run_epc(self, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
        command = (sys.executable, "-B", BOOTSTRAP, "doctor")
        return run(*command, cwd=cwd, env=dict(self.env, **env), check=False)

    def epc(self, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
        """A run that succeeds and prints the release's output."""
        result = self.run_epc(cwd, **env)
        self.assertEqual((result.returncode, result.stdout), (0, self.OUTPUT), result.stderr)
        return result

    def modules(self, folder: Path) -> list[Path]:
        found = sorted((folder / "lib").rglob("*.py"))
        self.assertEqual(len(found), 2)
        return found

    def bytecode(self, module: Path) -> Path:
        """The bytecode file of module for PATH's python3."""
        return module.parent / "__pycache__" / f"{module.stem}.{TAG}.pyc"

    def assert_holds_bytecode(self, folder: Path) -> None:
        for module in self.modules(folder):
            with self.subTest(module=str(module.relative_to(folder))):
                self.assertTrue(self.bytecode(module).is_file())

    def assert_imports_from_bytecode(self, stderr: str) -> None:
        """stderr is that of a run under PYTHONVERBOSE."""
        for module in self.modules(self.folder):
            with self.subTest(module=str(module.relative_to(self.folder))):
                self.assertIn(f"code object from {str(self.bytecode(module))!r}", stderr)

    def files(self, folder: Path) -> dict[Path, tuple[int, bytes]]:
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes())
            for path in folder.rglob("*")
            if path.is_file()
        }

    def test_a_release_fetched_into_a_version_folder_holds_bytecode_which_its_command_imports(
        self,
    ) -> None:
        stderr = self.epc(self.ws, PYTHONVERBOSE="1").stderr
        self.assert_holds_bytecode(self.folder)
        self.assert_imports_from_bytecode(stderr)

    def test_a_release_fetched_into_the_cache_holds_bytecode_of_each_module_of_its_library(
        self,
    ) -> None:
        outside = self.dir / "outside"
        outside.mkdir()
        self.epc(outside)
        self.assert_holds_bytecode(self.dir / "cache" / PYKIT_COMMIT)

    def test_a_run_of_a_fetched_release_reads_an_edited_module_over_its_bytecode(self) -> None:
        self.epc(self.ws)
        (self.folder / "lib" / "kit" / "release.py").write_text('VERSION = "v2.0.0"\n')
        result = self.run_epc(self.ws)
        self.assertEqual(result.stdout, "v2.0.0 doctor\n", result.stderr)

    def test_the_kits_epc_writes_no_file_into_its_folder(self) -> None:
        kit = self.dir / "kit"
        for name in ("bin", "lib"):
            shutil.copytree(ROOT / name, kit / name, ignore=shutil.ignore_patterns("__pycache__"))
        before = self.files(kit)
        run(kit / "bin" / "epc", "-h", cwd=self.dir, env=self.env)
        self.assertEqual(self.files(kit), before)

    def test_the_bytecode_of_a_fetched_release_stays_valid_under_new_modification_times(
        self,
    ) -> None:
        self.epc(self.ws)
        for path in self.folder.rglob("*"):
            os.utime(path, (2_000_000_000, 2_000_000_000))
        self.assert_imports_from_bytecode(self.epc(self.ws, PYTHONVERBOSE="1").stderr)

    def test_a_fetch_under_a_pythonpycacheprefix_writes_the_bytecode_into_the_releases_folder(
        self,
    ) -> None:
        self.epc(self.ws, PYTHONPYCACHEPREFIX=str(self.dir / "prefix"))
        self.assert_holds_bytecode(self.folder)

    def test_a_fetch_whose_compile_fails_places_a_release_that_runs_and_prints_none_of_its_output(
        self,
    ) -> None:
        fake = self.dir / "fake"
        fake.mkdir()
        compiled = self.dir / "compiled"
        python = shutil.which("python3", path=self.env["PATH"])
        assert python is not None
        (fake / "python3").write_text(
            "#!/bin/sh\n"
            f'case " $* " in *" compileall "*) touch {shlex.quote(str(compiled))}; '
            "echo compile-out; echo compile-err >&2; exit 1;; esac\n"
            f'exec {shlex.quote(python)} "$@"\n'
        )
        (fake / "python3").chmod(0o755)
        path = os.pathsep.join((str(fake), self.env["PATH"]))
        self.assertEqual(self.epc(self.ws, PATH=path).stderr, "")
        self.assertTrue(compiled.exists())

    def test_a_fetch_with_no_python3_on_path_places_the_release_without_bytecode(self) -> None:
        tools = self.dir / "tools"
        tools.mkdir()
        git_path = shutil.which("git", path=self.env["PATH"])
        assert git_path is not None
        (tools / "git").symlink_to(git_path)
        self.run_epc(self.ws, PATH=str(tools))
        self.assertTrue((self.folder / "bin" / "epc").is_file())
        self.assertEqual(list(self.folder.rglob("__pycache__")), [])

    def test_a_version_folder_already_in_place_gains_no_bytecode(self) -> None:
        shutil.copytree(PYKIT, self.folder, ignore=shutil.ignore_patterns(".git"))
        self.epc(self.ws)
        self.assertEqual(list(self.folder.rglob("__pycache__")), [])


def archive(*names: str, links: dict[str, str] | None = None) -> bytes:
    """A release's archive: links, name -> target, then a file per name, under one top folder."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, target in (links or {}).items():
            link = tarfile.TarInfo(f"kit/{name}")
            link.type, link.linkname = tarfile.SYMTYPE, target
            tar.addfile(link)
        for name in names:
            tar.addfile(tarfile.TarInfo(f"kit/{name}"))
    return data.getvalue()


class ReleaseTreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.target = Path(tempfile.mkdtemp(dir=TMP))

    def test_write_tree_writes_an_archives_consumer_entries_and_no_other_top_level_entry(
        self,
    ) -> None:
        kept = (
            "bin/epc",
            "lib/epicycle/cli.py",
            "hooks/pre-commit",
            "skills/plan/SKILL.md",
            "agents/reviewer.md",
            "blocks/core.md",
            "DEVELOPMENT.md",
            "LICENSE",
        )
        skipped = (
            "AGENTS.md",
            "CLAUDE.md",
            "README.md",
            "tests/run-tests",
            "docs/skills/verify/SKILL.md",
            ".claude/settings.json",
            ".github/workflows/check.yml",
            "check",
            "epicycle.json",
            "ruff.toml",
            "pyproject.toml",
            "packaging/bootstrap.py",
        )
        links = {".agents/skills": "../skills"}
        launcher.write_tree(archive(*kept, *skipped, links=links), "0" * 40, self.target)
        written = (p.relative_to(self.target) for p in self.target.rglob("*") if not p.is_dir())
        self.assertEqual(sorted(p.as_posix() for p in written), sorted(kept))
        self.assertEqual(
            sorted(p.name for p in self.target.iterdir()),
            sorted({name.split("/")[0] for name in kept}),
        )

    def test_write_tree_refuses_an_unsafe_path_in_an_entry_it_writes_and_in_one_it_skips(
        self,
    ) -> None:
        cases: tuple[tuple[str, dict[str, str]], ...] = (
            ("lib/../out", {}),
            ("docs/../out", {}),
            ("lib/link/out", {"lib/link": ".."}),
            ("docs/link/out", {"docs/link": ".."}),
        )
        for name, links in cases:
            with self.subTest(name=name), self.assertRaises(launcher.Failure) as raised:
                launcher.write_tree(archive(name, links=links), "0" * 40, self.target)
            self.assertIn(f"kit/{name}", str(raised.exception))


class PackageSourceTest(unittest.TestCase):
    def test_the_launcher_modules_import_no_kit_module_besides_layout_and_environment(self) -> None:
        for module in LAUNCHER_MODULES:
            imported = re.findall(
                r"^from \.(\w*) import (.+)$", (ROOT / "lib" / module).read_text(), re.M
            )
            names = {name.strip() for package, names in imported for name in names.split(",")}
            with self.subTest(module=module):
                self.assertLessEqual(names, {"layout", "environment"})
                self.assertNotIn("import epicycle", (ROOT / "lib" / module).read_text())

    def test_the_package_tests_build_from_a_source_holding_no_ignored_build_output(self) -> None:
        base = Path(tempfile.mkdtemp(dir=TMP))
        root, source = base / "root", base / "source"
        for name in PACKAGE_FILES:
            if (ROOT / name).is_dir():
                (root / name).mkdir(parents=True)
                (root / name / "module.py").write_text("")
            else:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("")
        leftovers = (
            "packaging/epicycle_bootstrap.egg-info/PKG-INFO",
            "packaging/__pycache__/module.pyc",
            "packaging/build/lib/module.py",
            "packaging/dist/package.whl",
        )
        for leftover in leftovers:
            (root / leftover).parent.mkdir(parents=True, exist_ok=True)
            (root / leftover).write_text("")
        source.mkdir()
        copy_package_files(root, source)
        copied = sorted(str(p.relative_to(source)) for p in source.rglob("*") if p.is_file())
        self.assertEqual(
            copied,
            sorted(
                [
                    *(n for n in PACKAGE_FILES if not (ROOT / n).is_dir()),
                    *(f"{n}/module.py" for n in PACKAGE_FILES if (ROOT / n).is_dir()),
                ]
            ),
        )


@unittest.skipUnless(os.environ.get("KIT_PACKAGE_TESTS"), "./check --full runs the package tests")
class PackageTest(unittest.TestCase):
    """The package built once, as the release workflow builds it."""

    VERSION = "1.2.3"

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
        copy_package_files(ROOT, cls.source)
        git("add", "-A", cwd=cls.source)
        git("commit", "-qm", "feat: package", cwd=cls.source)
        git("tag", "-a", cls.tag, "-m", f"Release {cls.tag}", cwd=cls.source)
        workflow = WORKFLOW.read_text()
        cls.builds = re.findall(r"- run: python -m build(.*)", workflow)
        for arguments in cls.builds:
            run(sys.executable, "-m", "build", *arguments.split(), cwd=cls.source)
        cls.dists = cls.source / "dist"
        cls.venvs = 0

    def venv(self, *requirements: str) -> Path:
        type(self).venvs += 1
        path = self.dir / f"venv-{self.venvs}"
        run(sys.executable, "-m", "venv", path, cwd=self.dir)
        run(
            path / "bin" / "python",
            "-m",
            "pip",
            "install",
            "-q",
            "--disable-pip-version-check",
            "--no-index",
            "--find-links",
            self.dists,
            *requirements,
            cwd=self.dir,
        )
        return path

    def installed(self, venv: Path, name: str) -> str:
        return run(
            venv / "bin" / "python",
            "-c",
            f"import importlib.metadata as m; print(m.version({name!r}))",
            cwd=self.dir,
        ).stdout.strip()

    def test_the_package_builds_with_python_m_build_and_installs_into_a_fresh_virtual_environment(
        self,
    ) -> None:
        venv = self.venv("epicycle")
        self.assertEqual(self.installed(venv, "epicycle"), self.VERSION)
        ws = workspace(self.dir / "package", "main", kit="working tree")
        result = run(venv / "bin" / "epc", "doctor", cwd=ws / "main" / "app" / "src", env=ENV)
        self.assertEqual(result.stdout, "working tree doctor\n")
        result = run(venv / "bin" / "epc", "--version", cwd=ws, env=ENV)
        self.assertEqual(result.stdout.splitlines()[0], f"epc {self.VERSION}")

    def editable(self) -> tuple[Path, Path]:
        type(self).venvs += 1
        source, venv = self.dir / f"checkout-{self.venvs}", self.dir / f"venv-{self.venvs}"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        copy_package_files(ROOT, source)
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

    def test_an_editable_install_of_the_package_from_a_checkout_installs_epc_which_runs_that_checkouts_lib_epicycle_launcher_py(
        self,
    ) -> None:
        source, venv = self.editable()
        launcher = source / "lib" / "epicycle" / "launcher.py"
        launcher.write_text(
            launcher.read_text().replace(
                'LOCK_SYNOPSIS = "epc lock ', 'LOCK_SYNOPSIS = "checkout epc lock ', 1
            )
        )
        self.assertTrue(
            run(venv / "bin" / "epc", "lock", "-h", cwd=self.dir, env=ENV).stdout.startswith(
                "usage: checkout epc lock "
            )
        )
        ws = workspace(self.dir / "editable", "main", kit="working tree")
        result = run(venv / "bin" / "epc", "doctor", cwd=ws / "main" / "app" / "src", env=ENV)
        self.assertEqual(result.stdout, "working tree doctor\n")

    def test_an_edit_to_the_checkouts_launcher_shows_at_the_next_epc_with_no_reinstall(
        self,
    ) -> None:
        source, venv = self.editable()
        self.assertTrue(
            run(venv / "bin" / "epc", "lock", "-h", cwd=self.dir, env=ENV).stdout.startswith(
                "usage: epc lock "
            )
        )
        launcher = source / "lib" / "epicycle" / "launcher.py"
        launcher.write_text(
            launcher.read_text().replace(
                'LOCK_SYNOPSIS = "epc lock ', 'LOCK_SYNOPSIS = "edited epc lock ', 1
            )
        )
        self.assertTrue(
            run(venv / "bin" / "epc", "lock", "-h", cwd=self.dir, env=ENV).stdout.startswith(
                "usage: edited epc lock "
            )
        )

    def test_an_editable_install_serves_epc_lock_from_the_checkouts_lock_module(self) -> None:
        source, venv = self.editable()
        lock = source / "lib" / "epicycle" / "lock.py"
        lock.write_text(
            lock.read_text().replace(
                "MARKER = environment.TURN.name", 'MARKER = "EPICYCLE_CHECKOUT_TURN"', 1
            )
        )
        cache = self.dir / "editable-cache"
        result = run(
            venv / "bin" / "epc",
            "lock",
            "--",
            sys.executable,
            "-c",
            "import os; print(os.environ['EPICYCLE_CHECKOUT_TURN'])",
            cwd=self.dir,
            env=dict(ENV, EPICYCLE_CACHE=str(cache)),
        )
        pid, _, check = result.stdout.strip().partition(":")
        self.assertTrue(pid.isdigit(), result.stdout)
        self.assertEqual(check, str(cache.resolve() / "lock" / "check"))
        self.assertTrue((cache / "lock" / "check").is_file())

    def test_the_package_ships_epicycle_lock_py_and_the_installed_epc_imports_it(self) -> None:
        venv = self.venv("epicycle")
        found = self.epc_module(venv, "epicycle.lock")
        self.assertIn(venv.resolve(), found.parents)
        self.assertEqual(found.parts[-2:], ("epicycle", "lock.py"))

    def test_the_package_ships_epicycle_environment_py_and_the_installed_epc_imports_it(
        self,
    ) -> None:
        venv = self.venv("epicycle")
        found = self.epc_module(venv, "epicycle.environment")
        self.assertIn(venv.resolve(), found.parents)
        self.assertEqual(found.parts[-2:], ("epicycle", "environment.py"))

    def test_the_installed_epc_runs_each_folders_kit_version(self) -> None:
        venv = self.venv("epicycle")
        env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(REMOTE),
            EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz",
        )
        outside = self.dir / "epc-outside"
        outside.mkdir()
        ws = workspace(self.dir / "epc", "v0.9.0")
        for cwd, expected in (
            (ws / "feat/data" / "app", "v0.9.0 doctor -v\n"),
            (outside, "v0.10.0 doctor -v\n"),
        ):
            with self.subTest(cwd=cwd.name):
                self.assertEqual(
                    run(venv / "bin" / "epc", "doctor", "-v", cwd=cwd, env=env).stdout, expected
                )

    def test_the_package_builds_at_the_version_of_its_release_tag(self) -> None:
        self.assertEqual(len(self.builds), 1, self.builds)
        built = sorted(p.name for p in self.dists.iterdir())
        self.assertEqual(
            built, [f"epicycle-{self.VERSION}-py3-none-any.whl", f"epicycle-{self.VERSION}.tar.gz"]
        )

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
        self.assertEqual(re.findall(r"--outdir (\S+)", workflow), ["dist"])
        self.assertNotIn("packages-dir", workflow)  # the publish action's default, dist/

    def test_the_sdist_holds_the_package_files_alone(self) -> None:
        with tarfile.open(self.dists / f"epicycle-{self.VERSION}.tar.gz") as sdist:
            held = sorted(
                m.name.split("/", 1)[1] for m in sdist if m.isfile() and ".egg-info/" not in m.name
            )
        self.assertEqual(
            held,
            sorted(
                [
                    "LICENSE",
                    "PKG-INFO",
                    "README.md",
                    *(f"lib/{m}" for m in LAUNCHER_MODULES),
                    "packaging/epicycle_bootstrap.py",
                    "pyproject.toml",
                    "setup.cfg",
                ]
            ),
        )


if __name__ == "__main__":
    unittest.main()
