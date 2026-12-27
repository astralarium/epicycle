"""The installed epc command (lib/epicycle/launcher.py) and the package that holds the kit."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from collections.abc import Mapping
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from hoststub import HostStub
from test_clone import release_kit
from test_epicycle import ENV
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import copy_tree
from test_epicycle import git
from test_epicycle import index_entry
from test_epicycle import own_index
from test_epicycle import run
from test_epicycle import serve
from test_epicycle import served
from test_epicycle import tree
from test_layout import off_layout_worktrees

from epicycle import launcher  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import release  # noqa: E402

# python3's arguments that run the installed epc command from this checkout, ahead of epc's own.
# PYTHONPATH names lib/.
INSTALLED = ("-P", "-c", "import sys; from epicycle.launcher import main; sys.exit(main())")
STUB = FIXTURES / "bootstrap" / "epc"
# The Python fixture kit, tagged only v1.0.0: its bin/epc imports each module of its lib/.
BYTECODE_KIT = FIXTURES / "bytecode-kit"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
# The top-level entries of the kit that the package holds.
KIT_ENTRIES = ("bin", "lib", "skills", "agents", "blocks", "DEVELOPMENT.md", "LICENSE")
# Distribution -> the oldest version the build-system tables require; None for any.
BUILD_TOOLS = {"build": None, "setuptools": 77, "setuptools-scm": 8}


# The remedy the launcher names for an unrunnable workspace pin.
REPIN = (
    "run `epc --kit <version> install <version>` at the workspace root, naming a release that runs"
)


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
INDEX: Path
PYKIT: Path
PYKIT_INDEX: Path
TAG: str


def setUpModule() -> None:
    global TMP, INDEX, PYKIT, PYKIT_INDEX, TAG
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-bootstrap-test."))
    INDEX = release_kit(TMP)
    PYKIT = TMP / "pykit"
    shutil.copytree(BYTECODE_KIT, PYKIT, ignore=shutil.ignore_patterns("__pycache__"))
    run("git", "init", "-q", "-b", "main", PYKIT, cwd=TMP)
    git("add", "-A", cwd=PYKIT)
    git("commit", "-qm", "feat: kit v1.0.0", cwd=PYKIT)
    git("tag", "-a", "v1.0.0", "-m", "Release v1.0.0", cwd=PYKIT)
    PYKIT_INDEX = serve(PYKIT, TMP)
    # The bytecode tag of PATH's python3, which runs a fetched release's bin/epc.
    TAG = run(
        "python3", "-c", "import sys; print(sys.implementation.cache_tag)", cwd=TMP
    ).stdout.strip()


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def install(folder: Path, version: str | None) -> Path:
    """The lib/ of an installed package in folder: this checkout's launcher with the stub kit,
    as the release version, or as a checkout where None."""
    shutil.rmtree(folder, ignore_errors=True)
    copy_tree(ROOT / "lib", folder / "lib")
    (folder / "bin").mkdir()
    shutil.copy2(STUB, folder / "bin" / "epc")
    (folder / "lib" / "release").write_text(f"{version or 'checkout'}\n")
    if version:
        (folder / "releases.json").write_text(json.dumps([{"version": version, "notes": ""}]))
    return folder / "lib"


def checkout(path: Path, *, pin: str | None = None, kit: str | None = None) -> Path:
    """pin writes an epicycle.json of that version;
    kit makes it a checkout of the kit, its bin/epc the stub and its lib/release kit.
    """
    path.mkdir(parents=True)
    run("git", "init", "-q", "-b", "main", path, cwd=path)
    if pin:
        (path / "epicycle.json").write_text(json.dumps({"version": pin, "check": "true"}))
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


def workspace(root: Path, version: str, **primary: Any) -> Path:
    """A one-repo workspace at root pinned at version, holding primary's checkout() options."""
    root.mkdir(parents=True)
    (root / "epicycle.json").write_text(
        json.dumps(
            {
                "repos": {"app": {"remotes": {"origin": "https://example.invalid/app.git"}}},
                "version": version,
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
        self.env = served(INDEX, self.dir / "cache")
        self.installed(None)
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def installed(self, version: str | None) -> None:
        self.env["PYTHONPATH"] = str(install(self.dir / "installed", version))

    def offline(self) -> None:
        self.env["EPICYCLE_INDEX"] = (self.dir / "absent.json").as_uri()

    def run_epc(self, *args: object, cwd: str | Path) -> subprocess.CompletedProcess[str]:
        return run(sys.executable, "-B", *INSTALLED, *args, cwd=cwd, env=self.env, check=False)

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
        return self.names(ws / ".epicycle")

    def names(self, folder: Path) -> list[str]:
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def test_the_epc_command_in_a_subfolder_of_a_task_worktree_runs_the_version_the_workspace_pins(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertEqual(
            self.epc("doctor", "-v", cwd=ws / ".tasks" / "feat/data" / "1.1" / "app" / "src"),
            "v0.9.0 doctor -v\n",
        )
        for where in (ws, ws / "main" / "app" / "src", ws / "feat/data" / "app", ws / ".tasks"):
            with self.subTest(where=str(where.relative_to(ws))):
                self.assertEqual(self.epc("worktree", "list", cwd=where), "v0.9.0 worktree list\n")
        for command in ("init", "clone", "convert"):
            with self.subTest(command):
                self.assertEqual(self.epc(command, cwd=ws), f"v0.9.0 {command}\n")

    def test_the_installed_release_runs_outside_a_workspace_and_in_one_that_pins_nothing_offline(
        self,
    ) -> None:
        self.installed("v0.11.0")
        self.offline()
        ws = workspace(self.dir / "ws", "")
        for cwd, args in (
            (self.outside, ("doctor",)),
            (checkout(self.dir / "project", pin="v0.9.0") / "src", ("install", "1.0.0")),
            (self.outside, ("guard", "-h")),
            (self.outside, ("guard", "--cwd", ".")),
            (self.outside, ("init",)),
            (ws, ("convert",)),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.epc(*args, cwd=cwd), f"v0.11.0 {' '.join(args)}\n")
        self.assertEqual(self.versions(ws), [])

    def test_each_command_but_the_guard_and_the_lock_keeps_the_installed_release_in_the_cache(
        self,
    ) -> None:
        self.installed("v0.11.0")
        self.offline()
        cache = self.dir / "cache" / "kit"
        self.epc("guard", cwd=self.outside)
        self.epc("lock", "--", "true", cwd=self.outside)
        self.assertEqual(self.names(cache), [])
        ws = workspace(self.dir / "ws", "v0.11.0")
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=ws / "main" / "app"), "v0.11.0 hook pre-commit\n"
        )
        self.assertEqual(self.names(cache), ["v0.11.0"])
        with self.subTest("a workspace runs its release after an upgrade of the package"):
            shutil.rmtree(ws / ".epicycle")
            self.installed("v0.12.0")
            self.assertEqual(self.epc("doctor", cwd=ws), "v0.11.0 doctor\n")
            self.assertEqual(self.names(cache), ["v0.11.0", "v0.12.0"])

    def test_the_installed_release_is_placed_where_the_cache_cannot_be_written(self) -> None:
        self.installed("v0.11.0")
        self.offline()
        (self.dir / "cache").write_text("")
        ws = workspace(self.dir / "ws", "v0.11.0")
        self.assertEqual(self.epc("doctor", cwd=ws), "v0.11.0 doctor\n")

    def test_a_workspace_fetches_its_pinned_release_once_and_the_next_takes_it_from_the_cache_offline(
        self,
    ) -> None:
        for name in ("first", "next"):
            with self.subTest(name):
                ws = workspace(self.dir / name, "v0.9.0")
                app = ws / "main" / "app"
                self.assertEqual(self.epc("doctor", cwd=app), "v0.9.0 doctor\n")
                self.offline()
                self.assertEqual(self.epc("hook", "pre-push", cwd=app), "v0.9.0 hook pre-push\n")
                self.assertEqual(self.versions(ws), ["v0.9.0"])
                shutil.rmtree(ws)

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

    def test_processes_that_place_one_version_at_once_leave_one_whole_folder(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        command = [sys.executable, "-B", *INSTALLED, "doctor"]
        runs = [
            subprocess.Popen(command, cwd=ws, env=self.env, stdout=subprocess.PIPE, text=True)
            for _ in range(4)
        ]
        self.assertEqual([run.communicate()[0] for run in runs], ["v0.9.0 doctor\n"] * 4)
        cache = self.dir / "cache" / "kit"
        for folder in (ws / ".epicycle", cache):
            self.assertEqual(self.names(folder), ["v0.9.0"])
        self.assertEqual(tree(ws / ".epicycle" / "v0.9.0"), tree(cache / "v0.9.0"))

    def test_place_keeps_a_release_placed_meanwhile_and_clears_only_the_folders_of_dead_runs(
        self,
    ) -> None:
        def make(folder: Path, name: str) -> None:
            (folder / "bin").mkdir(parents=True)
            (folder / "bin" / "epc").write_text(name)

        for name in ("absent", "damaged"):
            with self.subTest(name):
                place = self.dir / name / "v0.9.0"
                for left in ("dead", "alive"):
                    (place.parent / f"{launcher.PLACING}{left}").mkdir(parents=True)
                os.utime(place.parent / f"{launcher.PLACING}dead", (0, 0))
                if name == "damaged":
                    (place / "lib").mkdir(parents=True)

                def write(made: Path) -> None:
                    make(made, "ours")
                    make(place, "theirs")

                launcher.place(place, write)
                self.assertEqual((place / "bin" / "epc").read_text(), "theirs")
                self.assertEqual(self.names(place.parent), [f"{launcher.PLACING}alive", "v0.9.0"])

    def assert_index_refused(self, url: str, reason: str) -> None:
        """A workspace command is refused in one line that has url and reason,
        and leaves no folder in the workspace or the cache."""
        self.env["EPICYCLE_INDEX"] = url
        ws = Path(tempfile.mkdtemp(dir=self.dir)) / "ws"
        workspace(ws, "v0.9.0")
        said = self.refused("doctor", cwd=ws)
        self.assertRegex(said, r"\Aepc: [^\n]+\n\Z")
        self.assertIn(url, said)
        self.assertIn(reason, said)
        self.assertEqual((self.versions(ws), self.names(self.dir / "cache" / "kit")), ([], []))

    def test_a_wheel_that_is_not_the_releases_is_refused_and_leaves_no_folder(self) -> None:
        page = own_index(INDEX, self.dir / "index", {})
        wheel = page.parent / "epicycle-0.9.0-py3-none-any.whl"
        whole = wheel.read_bytes()

        def change(**fields: object) -> None:
            data = json.loads(page.read_text())
            data["files"] = [{**index_entry(wheel), **fields}]
            page.write_text(json.dumps(data))

        for name, fields in (("another", {"sha256": "0" * 64}), ("none", {})):
            with self.subTest(sha256=name):
                change(hashes=fields)
                self.assert_index_refused(page.as_uri(), "SHA-256")
        with self.subTest("cut off"):
            change()
            wheel.write_bytes(whole[:-30])
            self.assert_index_refused(page.as_uri(), "SHA-256")
        with self.subTest("not a zip"):
            change()
            self.assert_index_refused(page.as_uri(), "is damaged")
        for name in ("a wrong checksum", "an unknown compression"):
            with self.subTest(name):
                with zipfile.ZipFile(wheel, "w") as packed:
                    packed.writestr("epicycle_kit/bin/epc", "")
                    packed.writestr("epicycle_kit/lib/a.py", "content of a")
                    packed.writestr("epicycle_kit/lib/b.py", "")
                    if name == "an unknown compression":
                        packed.getinfo("epicycle_kit/lib/a.py").compress_type = 99
                wheel.write_bytes(wheel.read_bytes().replace(b"content of a", b"another text"))
                change()
                self.assert_index_refused(page.as_uri(), "is damaged")
        with self.subTest("another layout"):
            with zipfile.ZipFile(wheel, "w") as packed:
                packed.writestr("epicycle_bootstrap.py", "")
            change()
            self.assert_index_refused(page.as_uri(), "has no epicycle_kit/bin/epc")
        with self.subTest("missing"):
            wheel.unlink()
            self.assert_index_refused(page.as_uri(), "cannot fetch v0.9.0")

    def test_a_page_that_is_not_an_index_of_api_version_1_is_refused(self) -> None:
        page = self.dir / "index.json"
        meta = {"api-version": "1.0"}
        for text, reason in (
            ("<html>portal</html>", "is not a project's page"),
            ("[]", "is not a project's page"),
            (json.dumps({"meta": meta}), "is not a project's page"),
            (json.dumps({"meta": meta, "files": [{}]}), "is not a project's page"),
            (json.dumps({"meta": {"api-version": "2.0"}, "files": []}), "API version 2.0"),
        ):
            with self.subTest(text):
                page.write_text(text)
                self.assert_index_refused(page.as_uri(), reason)
        page.unlink()
        self.assert_index_refused(page.as_uri(), "cannot read")

    def http_index(self, cuts: Sequence[str] = (), moved: Mapping[str, str] | None = None) -> str:
        """The URL of a server of the index's folder, which sends half of each path in cuts
        and redirects each path in moved to its target."""

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                target = (moved or {}).get(self.path)
                if target:
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                    return
                file = INDEX.parent / self.path.rpartition("/")[2]
                if not self.path.startswith("/simple/") or not file.is_file():
                    self.send_error(404)
                    return
                whole = file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(whole)))
                self.end_headers()
                self.wfile.write(whole[: len(whole) // 2] if file.name in cuts else whole)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_a_download_that_the_connection_cuts_off_is_refused(self) -> None:
        for name, reason in (
            ("epicycle-0.9.0-py3-none-any.whl", "SHA-256"),
            ("index.json", "is not a project's page"),
        ):
            with self.subTest(name):
                url = self.http_index(cuts=[name])
                self.assert_index_refused(f"{url}/simple/index.json", reason)

    def test_a_wheels_relative_url_is_read_from_the_address_an_index_redirects_to(self) -> None:
        url = self.http_index(moved={"/index": "/simple/index.json"})
        self.env["EPICYCLE_INDEX"] = f"{url}/index"
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertEqual(self.epc("doctor", cwd=ws), "v0.9.0 doctor\n")

    @unittest.skipIf(os.geteuid() == 0, "root writes any folder")
    def test_a_release_cached_in_read_only_folders_is_placed_where_it_can_be_deleted(self) -> None:
        self.epc("--kit", "v0.9.0", "doctor", cwd=self.outside)
        cached = self.dir / "cache" / "kit" / "v0.9.0"
        ws = workspace(self.dir / "ws", "v0.9.0")
        for folder in [cached, *(path for path in cached.rglob("*") if path.is_dir())]:
            folder.chmod(0o555)
            self.addCleanup(folder.chmod, 0o755)
        self.assertEqual(self.epc("doctor", cwd=ws), "v0.9.0 doctor\n")
        self.assertEqual(self.versions(ws), ["v0.9.0"])
        shutil.rmtree(ws / ".epicycle" / "v0.9.0")

    def test_a_download_past_its_bounds_is_refused(self) -> None:
        for bound in ("DOWNLOAD_BYTES", "DOWNLOAD_SECONDS"):
            with (
                self.subTest(bound),
                mock.patch.object(launcher, bound, 1e-9),
                self.assertRaisesRegex(launcher.Failure, "cannot read the index .*: it "),
            ):
                launcher.Releases(INDEX.as_uri(), self.dir / "cache").newest()

    def test_the_newest_release_passes_over_a_trial(self) -> None:
        trial = {"filename": "epicycle-0.11.0rc7-py3-none-any.whl"}
        page = own_index(INDEX, self.dir / "index", {"v0.10.0": trial})
        self.assertEqual(launcher.Releases(page.as_uri(), self.dir / "cache").newest(), "v0.9.0")

    def test_an_index_whose_path_holds_an_escaped_at_sign_is_read(self) -> None:
        folder = self.dir / "@home"
        shutil.copytree(INDEX.parent, folder)
        self.env["EPICYCLE_INDEX"] = (folder / INDEX.name).as_uri()
        self.assertIn("%40home", self.env["EPICYCLE_INDEX"])
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.assertEqual(self.epc("doctor", cwd=ws), "v0.9.0 doctor\n")

    def test_an_index_with_a_user_name_or_password_is_refused_and_not_repeated(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        for user in ("alice@", "alice:secretphrase@", "alice:secret/phrase@"):
            with self.subTest(user):
                self.env["EPICYCLE_INDEX"] = f"https://{user}example.invalid/simple/epicycle/"
                said = self.refused("doctor", cwd=ws)
                self.assertRegex(said, r"\Aepc: EPICYCLE_INDEX [^\n]+\n\Z")
                for word in ("alice", "secret", "phrase"):
                    self.assertNotIn(word, said)
        for name, target in (
            ("a port", "http://alice:secret/phrase@files.invalid/"),
            ("another scheme", "other://alice:secretphrase@files.invalid/"),
        ):
            with self.subTest(redirect=name):
                url = f"{self.http_index(moved={'/index': target})}/index"
                self.env["EPICYCLE_INDEX"] = url
                said = self.refused("doctor", cwd=ws)
                self.assertRegex(said, rf"\Aepc: cannot read the index {url}: [^\n]+\n\Z")
                for word in ("alice", "secret", "phrase"):
                    self.assertNotIn(word, said)
        page = self.dir / "index.json"
        data = json.loads(INDEX.read_text())
        for file in data["files"]:
            file["url"] = "http://alice:secret/phrase@files.invalid/x.whl"
        page.write_text(json.dumps(data))
        self.env["EPICYCLE_INDEX"] = page.as_uri()
        said = self.refused("doctor", cwd=ws)
        self.assertIn("cannot fetch v0.9.0", said)
        for word in ("alice", "secret", "phrase"):
            self.assertNotIn(word, said)

    def test_a_pin_of_a_release_nobody_has_is_refused_with_the_command_that_sets_another(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v7.7.7")
        self.assertEqual(
            self.refused("doctor", cwd=ws),
            f"epc: the index {INDEX.as_uri()} has no release v7.7.7; {REPIN}\n",
        )
        ws = workspace(self.dir / "repo-ws", "v0.9.0", pin="v7.7.7")
        self.assertIn(
            "has no release v7.7.7; run `epc update <version>` in a task worktree of app\n",
            self.refused("hook", "pre-commit", cwd=ws / "main" / "app"),
        )

    def test_epc_hook_in_a_checkout_pinned_at_another_version_than_the_workspace_runs_the_checkouts_version(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0", pin="v0.9.0")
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
        (worktree / "epicycle.json").write_text(json.dumps({"version": "v0.9.0", "check": "true"}))
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=worktree / "src"), "v0.9.0 hook pre-commit\n"
        )
        self.assertEqual(self.epc("doctor", cwd=worktree), "v0.10.0 doctor\n")

    def test_epc_hook_outside_a_workspace_refuses_without_the_network_naming_epc_setup(
        self,
    ) -> None:
        project = checkout(self.dir / "project", pin="v0.9.0")
        self.offline()
        self.assertIn("run `epc setup`", self.refused("hook", "pre-commit", cwd=project / "src"))

    def test_epc_hook_in_a_linked_worktree_outside_the_workspace_runs_the_version_it_pins_else_the_workspaces(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0")
        beside = self.dir / "beside"
        git("worktree", "add", "-q", "-b", "fix/b", beside, cwd=ws / "main" / "app")
        self.assertEqual(
            self.epc("hook", "pre-commit", cwd=beside / "src"), "v0.10.0 hook pre-commit\n"
        )
        (beside / "epicycle.json").write_text(json.dumps({"version": "v0.9.0"}))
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
                self.assertIn("run `epc setup`", self.refused("hook", "pre-commit", cwd=folder))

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
        for folder, command, runs in (
            (self.dir / "main-kit", "hook", "main-kit"),
            (self.dir / "main-kit", "doctor", "checkout"),
            (self.dir / "main-tool", "hook", "kit primary"),
            (self.dir / "release-kit", "hook", "v0.9.0"),
            (on_main / "main" / "app", "hook", "kit primary"),
            (on_main / "feat/data" / "app", "hook", "kit feature"),
            (on_main / "feat/data" / "app", "doctor", "kit primary"),
            (on_main / "main" / "tool", "hook", "kit primary"),
            (released / "feat/data" / "app", "hook", "v0.9.0"),
            (released / "main" / "tool", "hook", "v0.9.0"),
            (lone, "doctor", "checkout"),
        ):
            with self.subTest(folder=str(folder.relative_to(self.dir)), command=command):
                self.assertEqual(self.epc(command, cwd=folder / "src"), f"{runs} {command}\n")
        self.assertIn("run `epc setup`", self.refused("hook", cwd=lone))

    def test_epc_version_prints_the_installed_version_and_the_workspaces_pin_without_the_network(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        self.offline()
        installed, pin = self.epc("--version", cwd=ws / "main" / "app").splitlines()
        self.assertRegex(installed, r"\Aepc( \S+|, from .+)\Z")
        self.assertEqual(pin, f"{ws} pins v0.9.0")
        self.assertEqual(self.epc("--version", cwd=self.outside), f"{installed}\n")

    def assert_newer_refused(self, *args: object, cwd: Path) -> None:
        """The installed v0.9.0 refuses v0.10.0 in one line and changes no file."""
        before = tree(cwd)
        self.assertRegex(
            self.refused(*args, cwd=cwd),
            r"\Aepc: [^\n]*v0\.10\.0[^\n]*v0\.9\.0[^\n]*`pipx upgrade epicycle`\n\Z",
        )
        self.assertEqual(tree(cwd), before)
        self.assertEqual(self.names(self.dir / "cache" / "kit"), ["v0.9.0"])

    def test_a_release_newer_than_the_installed_one_is_refused_before_anything_changes(
        self,
    ) -> None:
        self.installed("v0.9.0")
        self.env["EPICYCLE_INSTALLED"] = (
            "v9.9.9"  # an outer epc's, which the installed one replaces
        )
        ws = workspace(self.dir / "ws", "v0.10.0")
        self.assert_newer_refused("doctor", cwd=ws)
        self.assert_newer_refused("--kit", "0.10.0", "doctor", cwd=self.outside)
        with self.subTest("a version folder in place"):
            install(ws / ".epicycle" / "v0.10.0", "v0.10.0")
            self.assert_newer_refused("doctor", cwd=ws)
        with self.subTest("the guard judges by the pinned release"):
            self.assertEqual(self.epc("guard", cwd=ws), "v0.10.0 guard\n")

    def test_a_hook_of_a_checkout_that_pins_a_newer_release_is_refused_and_the_workspaces_commands_run(
        self,
    ) -> None:
        self.installed("v0.9.0")
        ws = workspace(self.dir / "ws", "v0.9.0", pin="v0.10.0")
        self.assertEqual(self.epc("doctor", cwd=ws / "main" / "app"), "v0.9.0 doctor\n")
        self.assert_newer_refused("hook", "pre-commit", cwd=ws / "main" / "app")

    def test_an_epc_installed_from_a_checkout_runs_a_release_of_any_version(self) -> None:
        self.env["EPICYCLE_INSTALLED"] = (
            "v0.1.0"  # an outer epc's, which the installed one replaces
        )
        ws = workspace(self.dir / "ws", "v0.10.0")
        self.assertEqual(self.epc("doctor", cwd=ws), "v0.10.0 doctor\n")
        self.assertEqual(self.epc("--kit", "0.10.0", "doctor", cwd=ws), "v0.10.0 doctor\n")

    def test_a_path_argument_given_in_a_subfolder_resolves_against_that_subfolder(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        for where in (ws / ".tasks" / "feat/data" / "1.1" / "app" / "src", self.outside):
            with self.subTest(where=where.name):
                self.assertEqual(self.epc("where", "..", cwd=where), f"{where.parent}\n")

    def test_epc_setup_runs_the_release_the_workspace_pins(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9.0")
        for where in (ws, ws / ".tasks" / "feat/data" / "1.1" / "app"):
            with self.subTest(where=where.name):
                self.assertEqual(self.epc("setup", cwd=where), "v0.9.0 setup\n")

    def test_the_epc_command_with_kit_runs_that_releases_command_inside_a_workspace_too(
        self,
    ) -> None:
        ws = workspace(self.dir / "ws", "v0.10.0")
        self.assertEqual(
            self.epc("--kit", "0.9.0", "doctor", cwd=ws / "main" / "app"), "v0.9.0 doctor\n"
        )
        self.assertEqual(self.epc("--kit=v0.10.0", "doctor", cwd=self.outside), "v0.10.0 doctor\n")

    def test_the_epc_command_refuses_a_workspace_pin_that_names_no_release(self) -> None:
        ws = workspace(self.dir / "ws", "v0.9")
        self.assertEqual(
            self.refused("doctor", cwd=ws),
            f"epc: 'v0.9' is not a release version (vMAJOR.MINOR.PATCH); {REPIN}\n",
        )

    def test_the_epc_command_names_a_kit_it_cannot_run_without_a_traceback(self) -> None:
        ws = workspace(self.dir / "ws", "main", kit="working tree")
        (ws / "main" / "app" / "bin" / "epc").chmod(0o644)
        self.assertEqual(
            self.refused("doctor", cwd=ws),
            f"epc: cannot run {ws / 'main' / 'app' / 'bin' / 'epc'}: Permission denied\n",
        )
        self.assertEqual(self.run_epc("guard", cwd=ws).returncode, 2)


class ReleaseOrderTest(unittest.TestCase):
    def test_a_trial_of_a_release_comes_after_the_releases_before_it_and_ahead_of_its_own(
        self,
    ) -> None:
        ordered = ["v0.1.9", "v0.2.0rc7", "v0.2.0rc10", "v0.2.0", "v0.2.1rc1", "v0.2.1", "v0.10.0"]
        self.assertEqual(sorted(reversed(ordered), key=launcher.release_order), ordered)
        for version in ("v0.2", "0.2.0", "v0.2.0rc", "v0.2.0rc0", "v0.2.0rc07", "v0.2.0-rc7", None):
            with self.subTest(version=version):
                self.assertIsNone(launcher.release_key(version))


class ReleaseBytecodeTest(unittest.TestCase):
    """A temporary directory per test, served the Python fixture kit's release v1.0.0,
    with PYTHONPYCACHEPREFIX unset."""

    OUTPUT = "v1.0.0 doctor\n"

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.env = dict(served(PYKIT_INDEX, self.dir / "cache"), PYTHONPATH=str(ROOT / "lib"))
        self.env.pop("PYTHONPYCACHEPREFIX", None)
        self.ws = workspace(self.dir / "ws", "v1.0.0")
        self.folder = self.ws / ".epicycle" / "v1.0.0"

    def run_epc(self, cwd: Path, *kit: str, **env: str) -> subprocess.CompletedProcess[str]:
        command = (sys.executable, "-B", *INSTALLED, *kit, "doctor")
        return run(*command, cwd=cwd, env=dict(self.env, **env), check=False)

    def epc(self, cwd: Path, *kit: str, **env: str) -> subprocess.CompletedProcess[str]:
        """A run that succeeds and prints the release's output."""
        result = self.run_epc(cwd, *kit, **env)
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
        self.epc(outside, "--kit", "v1.0.0")
        self.assert_holds_bytecode(self.dir / "cache" / "kit" / "v1.0.0")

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


class UpgradeTest(unittest.TestCase):
    """The installed package holds this checkout's kit, as a release that each test names."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP)).resolve()
        self.package = self.dir / "package"
        self.env = dict(
            served(self.dir / "absent.json", self.dir / "cache"),
            PYTHONPATH=str(self.package / "lib"),
        )
        self.ws = self.dir / "ws"

    def installed(self, version: str) -> None:
        shutil.rmtree(self.package, ignore_errors=True)
        for name in KIT_ENTRIES:
            source = ROOT / name
            if source.is_dir():
                copy_tree(source, self.package / name)
        (self.package / "releases.json").write_text(json.dumps([{"version": version, "notes": ""}]))

    def epc(self, *args: object, cwd: Path) -> None:
        run(sys.executable, "-B", *INSTALLED, *args, cwd=cwd, env=self.env)

    def assert_newer_refused(self, *args: object, cwd: Path) -> str:
        """The installed v0.11.0 refuses v0.12.0; returns the output."""
        result = run(sys.executable, "-B", *INSTALLED, *args, cwd=cwd, env=self.env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stderr, r"v0\.12\.0\b.*v0\.11\.0.*`pipx upgrade epicycle`")
        return result.stdout + result.stderr

    def pinned(self) -> str | None:
        return launcher.read_pin(self.ws)

    def test_epc_sync_reports_a_repo_that_pins_a_newer_release_and_places_it_after_an_upgrade(
        self,
    ) -> None:
        source = checkout(self.dir / "app", pin="v0.11.0")
        self.installed("v0.11.0")
        self.epc("clone", source, "--dir", "ws", cwd=self.dir)
        versions = self.ws / ".epicycle"
        before = tree(versions / "v0.11.0")
        config = source / "epicycle.json"
        config.write_text(json.dumps({"version": "v0.12.0", "check": "true"}))
        git("commit", "-qam", "chore: update epicycle", cwd=source)
        settings = self.ws / ".claude" / "settings.json"
        written = settings.read_bytes()
        settings.unlink()
        said = self.assert_newer_refused("sync", cwd=self.ws)
        lines = [line for line in said.splitlines() if "v0.12.0" in line]
        self.assertEqual(len(lines), 1, said)
        self.assertIn("main/app", lines[0])
        self.assertNotIn("epc update", said)
        self.assertEqual(launcher.read_pin(self.ws / "main" / "app"), "v0.12.0")
        self.assertEqual(settings.read_bytes(), written)
        self.assertFalse((versions / "v0.12.0").exists())
        self.installed("v0.12.0")
        self.epc("sync", cwd=self.ws)
        self.assertEqual(self.pinned(), "v0.11.0")
        self.assertEqual(tree(versions / "v0.11.0"), before)
        self.assertEqual(tree(versions / "v0.12.0"), tree(self.package))

    def test_epc_doctor_reports_a_repo_that_pins_a_newer_release_and_runs_none_of_it(self) -> None:
        self.installed("v0.11.0")
        self.epc("clone", checkout(self.dir / "app", pin="v0.11.0"), "--dir", "ws", cwd=self.dir)
        config = self.ws / "main" / "app" / "epicycle.json"
        config.write_text(json.dumps({"version": "v0.12.0", "check": "true"}))
        newer = install(self.ws / ".epicycle" / "v0.12.0", "v0.12.0").parent / "bin" / "epc"
        ran = self.dir / "ran"
        newer.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(ran))}\n")
        said = self.assert_newer_refused("doctor", cwd=self.ws)
        self.assertRegex(said, r"main/app: v0\.12\.0 ")
        self.assertNotIn("epc update", said)
        self.assertFalse(ran.exists())

    def test_epc_repo_add_of_a_repo_that_pins_a_newer_release_is_refused_and_changes_no_file(
        self,
    ) -> None:
        self.installed("v0.11.0")
        self.epc("clone", checkout(self.dir / "app", pin="v0.11.0"), "--dir", "ws", cwd=self.dir)
        before = tree(self.ws)
        source = checkout(self.dir / "lib", pin="v0.12.0")
        self.assert_newer_refused("repo", "add", source, cwd=self.ws)
        self.assertEqual(tree(self.ws), before)
        self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_convert_of_a_checkout_that_pins_a_newer_release_is_refused_and_moves_nothing(
        self,
    ) -> None:
        self.installed("v0.11.0")
        self.epc("clone", checkout(self.dir / "app", pin="v0.11.0"), "--dir", "ws", cwd=self.dir)
        lib = checkout(self.dir / "lib", pin="v0.12.0")
        git("remote", "add", "origin", "https://example.invalid/lib.git", cwd=lib)
        for fields in ({}, {"unknown": 1}):
            with self.subTest(fields=fields):
                (lib / "epicycle.json").write_text(
                    json.dumps({"version": "v0.12.0", "check": "true", **fields})
                )
                before = tree(self.ws), tree(lib)
                said = self.assert_newer_refused("convert", lib, "--dir", self.ws, cwd=self.dir)
                self.assertNotIn("epc update", said)
                self.assertEqual((tree(self.ws), tree(lib)), before)

    def test_epc_sync_of_a_missing_checkout_whose_newer_release_reads_its_config_names_the_upgrade(
        self,
    ) -> None:
        source = checkout(self.dir / "app", pin="v0.11.0")
        self.installed("v0.11.0")
        self.epc("clone", source, "--dir", "ws", cwd=self.dir)
        (source / "epicycle.json").write_text(json.dumps({"version": "v0.12.0", "unknown": 1}))
        git("commit", "-qam", "chore: update epicycle", cwd=source)
        shutil.rmtree(self.ws / "main" / "app")
        self.assertNotIn("epc update", self.assert_newer_refused("sync", cwd=self.ws))

    def test_epc_clone_of_a_repo_that_pins_a_newer_release_is_refused_and_leaves_no_folder(
        self,
    ) -> None:
        source = checkout(self.dir / "app", pin="v0.12.0")
        self.installed("v0.11.0")
        self.assert_newer_refused("clone", source, "--dir", "ws", cwd=self.dir)
        self.assertFalse(self.ws.exists())

    def test_epc_clone_by_an_older_release_hands_over_to_a_release_up_to_the_installed_one(
        self,
    ) -> None:
        source = checkout(self.dir / "app", pin="v0.12.0")
        for version in ("v0.11.0", "v0.12.0", "v0.13.0"):
            self.installed(version)
            self.epc("-h", cwd=self.dir)  # keeps the release in the cache
        self.epc("--kit", "v0.11.0", "clone", source, "--dir", "ws", cwd=self.dir)
        self.assertEqual(self.pinned(), "v0.12.0")

    def test_epc_update_to_a_newer_release_keeps_the_pin_until_an_upgrade_of_the_package(
        self,
    ) -> None:
        self.installed("v0.11.0")
        self.epc("init", "ws", cwd=self.dir)
        page = self.dir / "index.json"
        wheel = {"filename": "epicycle-0.12.0-py3-none-any.whl", "url": "absent", "hashes": {}}
        page.write_text(json.dumps({"meta": {"api-version": "1.4"}, "files": [wheel]}))
        self.env["EPICYCLE_INDEX"] = page.as_uri()
        for args in (("update",), ("update", "v0.12.0")):
            with self.subTest(args=args):
                self.assert_newer_refused(*args, cwd=self.ws)
                self.assertEqual(self.pinned(), "v0.11.0")
        self.installed("v0.12.0")
        self.epc("update", cwd=self.ws)
        self.assertEqual(self.pinned(), "v0.12.0")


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

    def test_the_wheel_holds_each_tracked_file_of_the_kits_folders_with_its_execute_bit_and_releases_json(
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
                    releases = json.loads(wheel.read("epicycle_kit/releases.json"))
                self.assertEqual(held, {**tracked, "releases.json": False, "setup.py": False})
                self.assertEqual(
                    releases,
                    [
                        {"version": f"v{version}", "notes": "No breaking changes."},
                        {"version": "v1.2.2", "notes": "Release v1.2.2"},
                    ],
                )

    def test_the_build_tools_get_no_token(self) -> None:
        self.assertEqual(self.tokens.read_text(), "")

    def test_epc_runs_from_an_installed_wheel(self) -> None:
        venv = self.venv(self.wheel)
        ws = workspace(self.dir / "package", "main", kit="working tree")
        result = run(venv / "bin" / "epc", "doctor", cwd=ws / "main" / "app" / "src", env=ENV)
        self.assertEqual(result.stdout, "working tree doctor\n")
        result = run(venv / "bin" / "epc", "--version", cwd=ws, env=ENV)
        self.assertEqual(result.stdout.splitlines()[0], f"epc {self.VERSION}")
        kit = self.epc_module(venv, "epicycle_kit.lib.epicycle.launcher").parents[2]
        self.assertIn(venv.resolve(), kit.parents)
        run(kit / "bin" / "epc", "-h", cwd=self.dir, env=ENV)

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

    def test_an_editable_install_runs_epc_from_its_checkout_and_follows_an_edited_launcher(
        self,
    ) -> None:
        source, venv = self.editable()
        ws = workspace(self.dir / "editable", "main", kit="working tree")
        result = run(venv / "bin" / "epc", "doctor", cwd=ws / "main" / "app" / "src", env=ENV)
        self.assertEqual(result.stdout, "working tree doctor\n")

        def usage() -> str:
            return run(venv / "bin" / "epc", "lock", "-h", cwd=self.dir, env=ENV).stdout

        self.assertTrue(usage().startswith("usage: epc lock "), usage())
        launcher = source / "lib" / "epicycle" / "launcher.py"
        launcher.write_text(
            launcher.read_text().replace(
                'LOCK_SYNOPSIS = "epc lock ', 'LOCK_SYNOPSIS = "edited epc lock ', 1
            )
        )
        self.assertTrue(usage().startswith("usage: edited epc lock "), usage())

    def test_an_installed_trial_makes_a_workspace_with_its_skills_and_agents_offline_and_moves_it_to_the_release_once_upgraded(
        self,
    ) -> None:
        venv = self.venv(self.trial)
        epc = venv / "bin" / "epc"
        env = served(self.dir / "absent.json", self.dir / "cache")
        env["PATH"] = os.pathsep.join((str(epc.parent), env["PATH"]))
        source = checkout(self.dir / "remote" / "app", pin=f"v{self.TRIAL}")
        run(epc, "clone", source, "--dir", "made", cwd=self.dir, env=env)
        ws = self.dir / "made"

        def pinned() -> str:
            return json.loads((ws / "epicycle.json").read_text())["version"]

        def linked(version: str) -> None:
            kit = (ws / ".epicycle" / version).resolve()
            for folder in ("skills", "agents"):
                for source in (self.source / folder).iterdir():
                    link = ws / ".claude" / folder / source.name
                    self.assertEqual(link.resolve(strict=True), kit / folder / source.name)
            for skill in (self.source / "skills").iterdir():
                self.assertTrue((ws / ".claude/skills" / skill.name / "SKILL.md").is_file())
                self.assertTrue((ws / ".agents/skills" / skill.name / "SKILL.md").is_file())
            for agent in (self.source / "agents").iterdir():
                self.assertTrue((ws / ".codex/agents" / f"{agent.stem}.toml").is_file())

        self.assertEqual(pinned(), f"v{self.TRIAL}")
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
        page = self.dir / "index.json"
        entry = {**index_entry(self.wheel), "url": self.wheel.as_uri()}
        page.write_text(json.dumps({"meta": {"api-version": "1.4"}, "files": [entry]}))
        env["EPICYCLE_INDEX"] = page.as_uri()
        self.pip_install(venv, self.wheel)
        updated = run(epc, "update", cwd=ws, env=env)
        self.assertEqual(pinned(), self.tag)
        linked(self.tag)
        self.assertIn(f"{self.tag}:", updated.stdout)
        self.assertIn(self.tag, run(epc, "--version", cwd=ws, env=env).stdout)

    def test_the_build_writes_the_versions_and_the_notes_to_the_runs_page(self) -> None:
        self.assertEqual(
            (self.dir / "summary").read_text(),
            release.summary(self.tag, f"v{self.TRIAL}", "No breaking changes.", "owner/kit", "123"),
        )

    def test_the_builds_trial_fails_a_wheel_without_releases_json_and_one_that_checks_no_commit(
        self,
    ) -> None:
        result = self.release("--try", self.wheel)
        self.assertEqual(result.returncode, 0, result.stderr)
        damaged = self.dir / self.wheel.name
        unchecked = b"\n\ndef run(hook: str = '') -> int:\n    return 0\n"
        for name, added, said in (
            ("releases.json", None, "is no release"),
            ("lib/epicycle/check.py", unchecked, "check.commit"),
        ):
            with self.subTest(name):
                with zipfile.ZipFile(self.wheel) as wheel, zipfile.ZipFile(damaged, "w") as packed:
                    for info in wheel.infolist():
                        content = wheel.read(info)
                        if info.filename == f"epicycle_kit/{name}":
                            if added is None:
                                continue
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
