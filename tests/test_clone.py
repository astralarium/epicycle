"""epc clone (bin/epc, lib/epicycle/workspace.py): a workspace built from a remote."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

from hoststub import HostStub
from test_epicycle import ENV
from test_epicycle import EPC as CHECKOUT_EPC
from test_epicycle import FIXTURES
from test_epicycle import ROOT
from test_epicycle import copy_tree
from test_epicycle import git
from test_epicycle import git_reporting
from test_epicycle import release_epc
from test_epicycle import run
from test_epicycle import serve

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle.git import Failure  # noqa: E402
from epicycle.git import git as kit_git  # noqa: E402

STUB = FIXTURES / "bootstrap" / "epc"
SETUP = 'echo "setup $(pwd -P)" >>"$KIT_TEST_LOG"'


def release_kit(tmp: Path) -> Path:
    """The page of an index in tmp that has the stub kit's releases v0.9.0 and v0.10.0."""
    kit = tmp / "kit"
    run("git", "init", "-q", "-b", "main", kit, cwd=tmp)
    (kit / "bin").mkdir()
    (kit / "lib").mkdir()
    shutil.copy2(STUB, kit / "bin" / "epc")
    for version in ("v0.9.0", "v0.10.0"):
        (kit / "lib" / "release").write_text(f"{version}\n")
        git("add", "-A", cwd=kit)
        git("commit", "-qm", f"feat: kit {version}", cwd=kit)
        git("tag", "-a", version, "-m", f"Release {version}", cwd=kit)
    return serve(kit, tmp)


# setUpModule's folder, the index page that has the fixture kit's releases, and release_epc's epc.
TMP: Path
INDEX: Path
EPC: Path


def setUpModule() -> None:
    global TMP, INDEX, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-clone-test.")).resolve()
    INDEX = release_kit(TMP)
    EPC = release_epc(TMP / "kit")


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def other_release(epc: Path, cache: Path, version: str) -> Path:
    """The kit of release_epc's epc as the release version in cache.
    Its epicycle.json files may hold a field `other`, and its workspace block names version."""
    kit = cache / "kit" / version
    copy_tree(epc.parent.parent, kit)
    (kit / "releases.json").write_text(json.dumps([{"version": version, "notes": ""}]))
    fields = kit / "lib" / "epicycle" / "config.py"
    text = fields.read_text()
    for known in ("CHECKOUT_FIELDS = (", "WORKSPACE_FIELDS = ("):
        assert known in text, known
        text = text.replace(known, f'{known}Field("other", "", OPTIONAL), ')
    fields.write_text(text)
    with (kit / "blocks" / "workspace.md").open("a") as block:
        block.write(f"\nWritten by {version}.\n")
    return kit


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


class GitProblemTest(unittest.TestCase):
    def test_git_problem_accepts_git_2_54_0_and_a_version_it_cannot_read(self) -> None:
        for version in ("2.54.0", "unknown"):
            with self.subTest(version=version):
                folder = Path(tempfile.mkdtemp(dir=TMP))
                env = git_reporting(folder, os.environ, version=version)
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertIsNone(config.git_problem())


class CloneCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_INDEX=INDEX.as_uri(),
            KIT_TEST_LOG=str(self.log),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def unread_index(self) -> None:
        """An index that fails a command which reads it."""
        self.env["EPICYCLE_INDEX"] = (self.dir / "absent.json").as_uri()

    def remote(
        self,
        config: Mapping[str, object] | None = None,
        name: str = "app",
        files: Mapping[str, Path] | None = None,
    ) -> Path:
        """config is the epicycle.json; files map path -> source file copied in."""
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if config is not None:
            (source / "epicycle.json").write_text(json.dumps(config))
        for path, copied in (files or {}).items():
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(copied, source / path)
        (source / "README.md").write_text(f"# {name}\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def pinned(self, version: str = "v0.10.0") -> Path:
        return self.remote(
            {
                "version": version,
                "check": "true",
                "checkout": {"setup": SETUP},
            }
        )

    def run_clone(
        self, *args: object, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run(
            sys.executable,
            "-B",
            EPC,
            "clone",
            *args,
            cwd=cwd or self.outside,
            env=env or self.env,
            check=False,
        )

    def clone(
        self, *args: object, cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = self.run_clone(*args, cwd=cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def refused(self, *args: object, cwd: Path | None = None) -> str:
        result = self.run_clone(*args, cwd=cwd)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def config(self, ws: Path) -> dict[str, Any]:
        return json.loads((ws / "epicycle.json").read_text())


class CloneTest(CloneCase):
    def test_epc_clone_with_a_git_below_the_floor_on_path_refuses_and_names_the_floor(self) -> None:
        remote = self.pinned()
        result = self.run_clone(remote, env=git_reporting(self.dir / "old-git", self.env))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr, "epc clone: needs git 2.54 or later; found git 2.53.0\n")
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_refuses_when_no_git_is_on_path_naming_it(self) -> None:
        remote = self.pinned()
        empty = self.dir / "no-git"
        empty.mkdir()
        result = self.run_clone(remote, env=dict(self.env, PATH=str(empty)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(
            result.stderr, "epc clone: needs git 2.54 or later; found no git on PATH\n"
        )
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_of_a_pinned_repo_builds_a_set_up_workspace_at_its_version(self) -> None:
        remote = self.pinned()
        made = self.clone(remote).stdout
        ws = self.outside / "app"
        main = ws / "main" / "app"
        with self.subTest("the primary checkout sits under the repo's name"):
            self.assertEqual([p.name for p in (ws / "main").iterdir()], ["app"])
            self.assertTrue((main / ".git").is_dir())
            self.assertEqual(git("branch", "--show-current", cwd=main), "main")
            self.assertEqual((main / "README.md").read_text(), "# app\n")
        with self.subTest("its origin is recorded under remotes"):
            origin = git("remote", "get-url", "origin", cwd=main)
            self.assertEqual(Path(origin).resolve(), remote.resolve())
            self.assertEqual(self.config(ws)["repos"], {"app": {"remotes": {"origin": origin}}})
        with self.subTest("the workspace is pinned at the repo's version"):
            self.assertEqual(
                {k: v for k, v in self.config(ws).items() if k != "repos"},
                {"version": "v0.10.0"},
            )
            self.assertEqual(sorted(p.name for p in (ws / ".epicycle").iterdir()), ["v0.10.0"])
            self.assertEqual(
                (ws / ".epicycle" / "v0.10.0" / "lib" / "release").read_text(), "v0.10.0\n"
            )
        with self.subTest("the repo's setup ran in the checkout"):
            self.assertEqual(self.log.read_text(), f"setup {main}\n")
        with self.subTest("the kit's hooks are in its git config"):
            self.assertEqual(hooks.problems(main), [])
        with self.subTest("a second clone changes no file"):
            before = snapshot(ws)
            self.clone(remote)
            self.assertEqual(snapshot(ws), before)
        with self.subTest("a clone names the user field and its file while the field is missing"):
            data, path = self.config(ws), ws.resolve() / "epicycle.json"
            path.write_text(json.dumps({**data, "user": "alice"}))
            named = self.clone(remote).stdout
            for said, count in ((made, 1), (named, 0)):
                lines = [line for line in said.splitlines() if '"user": ' in line]
                self.assertEqual(len(lines), count, said)
                self.assertTrue(all(str(path) in line for line in lines), said)
        with self.subTest("a clone names the setup command ahead of the command's output"):
            (main / "epicycle.json").unlink()
            data = self.config(ws)
            data["repos"]["app"]["checkout"] = {"setup": "echo ran-setup\n# \x1b[2K"}
            (ws / "epicycle.json").write_text(json.dumps(data))
            said = self.clone(remote).stderr
            named = f"epc: running checkout.setup of {main}: echo ran-setup\\n# \\x1b[2K\n"
            self.assertIn(named + "ran-setup\n", said)
        with self.subTest("a checkout holding only origin takes no gh-resolved"):
            run(sys.executable, "-B", EPC, "sync", cwd=ws, env=self.env)
            self.assertEqual(self.gh_resolved(main), [])

    def test_epc_clone_of_a_repo_holding_no_epicycle_json_pins_the_running_release(
        self,
    ) -> None:
        self.clone(self.remote(), "--dir", "ws")
        ws = self.outside / "ws"
        with self.subTest("the workspace is pinned at the running release"):
            self.assertEqual(
                {k: v for k, v in self.config(ws).items() if k != "repos"},
                {"version": "v0.10.0"},
            )
            self.assertEqual(
                (ws / ".epicycle" / "v0.10.0" / "lib" / "release").read_text(), "v0.10.0\n"
            )
        with self.subTest("the kit's hooks are in its git config"):
            self.assertEqual(hooks.problems(ws / "main" / "app"), [])

    def test_epc_clone_writes_the_kits_hooks_beside_the_repos_own_and_leaves_those(self) -> None:
        template = self.dir / "template"
        (template / "hooks").mkdir(parents=True)
        (template / "config").write_text("[core]\n\thooksPath = .githooks\n")
        own = "#!/bin/sh\necho own\n"
        (template / "hooks" / "pre-commit").write_text(own)
        self.clone(self.pinned(), env=dict(self.env, GIT_TEMPLATE_DIR=str(template)))
        main = self.outside / "app" / "main" / "app"
        self.assertEqual(git("config", "--local", "core.hooksPath", cwd=main), ".githooks")
        hooks_dir = main / ".git" / "hooks"
        self.assertEqual([p.name for p in hooks_dir.iterdir()], ["pre-commit"])
        self.assertEqual((hooks_dir / "pre-commit").read_text(), own)
        self.assertEqual(hooks.problems(main), [])

    def gh_resolved(self, checkout: Path) -> list[str]:
        return run(
            "git",
            "config",
            "--get-regexp",
            r"^remote\..*\.gh-resolved$",
            cwd=checkout,
            env=self.env,
            check=False,
        ).stdout.splitlines()

    def test_epc_clone_sets_remote_origin_gh_resolved_to_base_in_a_checkout_with_a_second_remote(
        self,
    ) -> None:
        setup = f"{SETUP} && git remote add upstream https://example.invalid/upstream.git"
        self.clone(
            self.remote(
                {
                    "version": "v0.10.0",
                    "check": "true",
                    "checkout": {"setup": setup},
                }
            ),
            "--dir",
            "ws",
        )
        main = self.outside / "ws" / "main" / "app"
        self.assertEqual(self.gh_resolved(main), ["remote.origin.gh-resolved base"])

    def test_epc_in_a_workspace_refuses_another_one_and_another_origin(self) -> None:
        remote = self.pinned()
        self.clone(remote)
        ws = self.outside / "app"
        lib = self.remote(name="lib")
        main = ws / "main" / "app"
        origin = self.config(ws)["repos"]["app"]["remotes"]["origin"]
        other = self.dir / "elsewhere" / "app.git"
        shutil.copytree(remote, other)
        before = snapshot(ws)
        for cwd, args in ((main, (lib,)), (ws, (lib,)), (self.outside, (lib, "--dir", "app/lib"))):
            with self.subTest(
                "clone inside", cwd=str(cwd.relative_to(self.outside)), args=args[1:]
            ):
                self.assertRegex(
                    self.refused(*args, cwd=cwd),
                    rf"^epc clone: .*[;,] run `epc repo add {re.escape(str(lib))}`( there)?\n$",
                )
                self.assertEqual(snapshot(ws), before)
        for cwd, args in ((ws, ()), (main, ()), (self.outside, ("app/inner",))):
            with self.subTest("init inside", cwd=str(cwd.relative_to(self.outside)), args=args):
                result = run(
                    sys.executable, "-B", EPC, "init", *args, cwd=cwd, env=self.env, check=False
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertRegex(result.stderr, r"^epc init: .* sits in the (workspace|checkout) ")
                self.assertEqual(snapshot(ws), before)
        with self.subTest("clone of another origin into its folder"):
            self.assertEqual(
                self.refused(other),
                f"epc clone: {ws} holds app from {origin}, and {other} is another origin\n",
            )
            self.assertEqual(snapshot(ws), before)

    def test_epc_init_builds_an_empty_workspace_with_its_pin_and_harness(self) -> None:
        result = run(
            sys.executable, "-B", EPC, "init", "ws", cwd=self.outside, env=self.env, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ws = self.outside / "ws"
        self.assertEqual(self.config(ws), {"repos": {}, "version": "v0.10.0"})
        self.assertEqual(
            (ws / ".epicycle" / "v0.10.0" / "lib" / "release").read_text(), "v0.10.0\n"
        )
        for harness in ("AGENTS.md", "CLAUDE.md", ".claude", ".codex"):
            with self.subTest(harness=harness):
                self.assertTrue((ws / harness).exists())

    def test_epc_install_in_a_workspace_that_pins_nothing_pins_the_running_release_offline(
        self,
    ) -> None:
        self.unread_index()
        # The installed command leaves its release there.
        copy_tree(EPC.parent.parent, self.dir / "cache" / "kit" / "v0.10.0")
        (self.outside / "epicycle.json").write_text(json.dumps({"repos": {}}))
        run(EPC, "install", cwd=self.outside, env=self.env)
        self.assertEqual(self.config(self.outside), {"repos": {}, "version": "v0.10.0"})

    def test_an_epc_of_a_checkout_refuses_to_pin_itself_and_names_kit(self) -> None:
        self.unread_index()
        plain = self.remote()
        for args in (("init", "ws"), ("clone", str(plain), "--dir", "ws")):
            with self.subTest(args[0]):
                result = run(CHECKOUT_EPC, *args, cwd=self.outside, env=self.env, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"run `epc --kit <version> {shlex.join(args)}`\n", result.stderr)
                self.assertEqual(list(self.outside.iterdir()), [])

    def test_the_newest_release_that_the_repos_pin_runs_epc_clone_with_its_arguments(self) -> None:
        older, newer = (
            self.remote({"version": version, "other": 1}, name=name)
            for name, version in (("older", "v0.8.0"), ("newer", "v0.9.0"))
        )
        for epc in (EPC, CHECKOUT_EPC):
            with self.subTest(epc=epc):
                args = ("clone", str(older), str(newer), "--dir", "my ws")
                result = run(epc, *args, cwd=self.outside, env=self.env)
                self.assertEqual((result.stdout, result.stderr), (f"v0.9.0 {' '.join(args)}\n", ""))
                self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_leaves_the_workspace_of_the_release_that_its_repo_pins(self) -> None:
        self.unread_index()
        for version in ("v0.9.5", "v0.11.0"):
            other_release(EPC, self.dir / "cache", version)
            remote = self.remote({"version": version, "other": 1}, name=version)
            with self.subTest(version):
                self.clone(remote, "--dir", version)
                ws = self.outside / version
                self.assertEqual(self.config(ws)["version"], version)
                self.assertIn(f"Written by {version}.", (ws / "AGENTS.md").read_text())
            with self.subTest(version, into="the workspace"):
                config = {**self.config(ws), "other": "x"}
                (ws / "epicycle.json").write_text(json.dumps(config))
                before = snapshot(ws)
                self.clone(remote, "--dir", version)
                self.assertEqual(snapshot(ws), before)

    def test_epc_clone_by_a_pin_of_a_release_nobody_has_changes_nothing_and_names_the_fix(
        self,
    ) -> None:
        lost = self.remote({"version": "v0.7.0"}, name="lost")
        said = self.refused(lost)
        self.assertRegex(said, r"\Aepc clone: [^\n]*v0\.7\.0[^\n]*`version`[^\n]* lost [^\n]*\n\Z")
        self.assertEqual(list(self.outside.iterdir()), [])
        with self.subTest("the kit in its place is another release"):
            kit = other_release(EPC, self.dir / "cache", "v0.7.0")
            shutil.copy2(EPC.parent.parent / "releases.json", kit)
            self.assertIn(str(kit), self.refused(lost))
        with self.subTest("the workspace pins it"):
            app = self.pinned()
            self.clone(app)
            path = self.outside / "app" / "epicycle.json"
            path.write_text(path.read_text().replace("v0.10.0", "v0.6.0"))
            before = snapshot(self.outside)
            self.assertIn("`epc --kit <version> install <version>`", self.refused(app))
            self.assertEqual(snapshot(self.outside), before)

    def test_a_kit_run_from_a_version_folder_places_the_indexs_release_and_not_itself(self) -> None:
        edited = self.dir / "ws" / ".epicycle" / "v0.10.0"
        copy_tree(EPC.parent.parent, edited)
        (edited / "lib" / "release").write_text("edited\n")
        run(edited / "bin" / "epc", "init", "made", cwd=self.outside, env=self.env)
        for versions in (self.dir / "cache" / "kit", self.outside / "made" / ".epicycle"):
            with self.subTest(versions.name):
                self.assertEqual((versions / "v0.10.0/lib/release").read_text(), "v0.10.0\n")

    def test_epc_clone_of_several_urls_builds_one_workspace_holding_each(self) -> None:
        app, lib = self.pinned(), self.remote(name="lib")
        self.clone(app, f"tools={lib}", "--dir", "ws")
        ws = self.outside / "ws"
        self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "tools"])
        self.assertEqual((ws / "main" / "tools" / "README.md").read_text(), "# lib\n")
        self.assertEqual(
            self.config(ws),
            {
                "repos": {
                    "app": {"remotes": {"origin": str(app)}},
                    "tools": {"remotes": {"origin": str(lib)}},
                },
                "version": "v0.10.0",
            },
        )
        before = snapshot(ws)
        self.clone(app, f"tools={lib}", "--dir", "ws")
        self.assertEqual(snapshot(ws), before)

    def test_epc_clone_stores_an_https_url_without_its_user_part_and_an_ssh_url_with_its_user(
        self,
    ) -> None:
        for url, bare, dropped in (
            ("https://alice:s3cret@example.invalid/app.git", "https://example.invalid/app.git", 1),
            ("ssh://git@example.invalid/app.git", "ssh://git@example.invalid/app.git", 0),
        ):
            with self.subTest(url=url):
                name = bare.partition(":")[0]
                remote = self.remote(name=name)
                env = dict(
                    self.env,
                    GIT_CONFIG_COUNT="1",
                    GIT_CONFIG_KEY_0=f"url.{remote}.insteadOf",
                    GIT_CONFIG_VALUE_0=bare,
                )
                result = self.clone(url, "--dir", name, env=env)
                ws = self.outside / name
                said = result.stdout + result.stderr
                self.assertEqual(said.count("dropped the credentials in the URL of app"), dropped)
                self.assertNotIn("s3cret", said + (ws / "epicycle.json").read_text())
                self.assertEqual(git("config", "remote.origin.url", cwd=ws / "main" / "app"), bare)

    def test_a_failed_clone_prints_no_user_part_of_its_url(self) -> None:
        url = "https://alice:s3cret@127.0.0.1:1/app.git"
        for args in ((url,), (f"app={url}",), (url, "https://bob:s3cret@127.0.0.1:1/lib.git")):
            with self.subTest(args=args):
                said = self.refused(*args)
                self.assertIn("https://127.0.0.1:1/app.git", said)
                for secret in ("alice", "bob", "s3cret"):
                    self.assertNotIn(secret, said)
        with self.assertRaises(Failure) as raised:
            kit_git("clone", "-q", url, "app", cwd=self.outside)
        self.assertNotIn("s3cret", str(raised.exception))

    def test_epc_clone_of_several_urls_without_dir_refuses(self) -> None:
        app, lib = self.pinned(), self.remote(name="lib")
        self.assertEqual(
            self.refused(app, lib),
            f"epc clone: takes --dir <dir> with several repos: the workspace's "
            f"folder; run `epc clone {app} {lib} --dir <dir>`\n",
        )
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_whose_pin_cannot_be_resolved_leaves_nothing_behind(self) -> None:
        remote = self.remote({"version": "v0.8.0", "check": "true"})
        stderr = self.refused(remote, "--dir", "ws")
        self.assertIn("has no release v0.8.0", stderr)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_refuses_a_repo_name_opening_with_a_dot_and_creates_nothing(self) -> None:
        remote = self.remote(name=".dotfiles")
        self.assertEqual(
            self.refused(remote),
            f"epc clone: {remote} takes the repo name '.dotfiles', which names no "
            "repo folder: letters, digits, ., _ and -, opening with neither . "
            "nor -\n",
        )
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_refuses_a_path_holding_a_file(self) -> None:
        (self.outside / "ws").write_text("a file\n")
        self.assertEqual(
            self.refused(self.pinned(), "--dir", "ws"),
            f"epc clone: {self.outside.resolve() / 'ws'} exists and is no empty folder; move it "
            "aside or name another with --dir\n",
        )
        self.assertEqual((self.outside / "ws").read_text(), "a file\n")


class ForkCloneTest(CloneCase):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.github = self.dir / "github"
        upstream = self.github / "up" / "lib.git"
        run("git", "clone", "-q", "--bare", self.remote(name="lib"), upstream, cwd=self.dir)
        run(
            "git",
            "clone",
            "-q",
            "--bare",
            upstream,
            self.github / "alice" / "lib.git",
            cwd=self.dir,
        )
        self.env.update(
            self.host.env(),
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.github}/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
        )
        self.host.repo("up/lib")
        self.host.repo("alice/lib", parent="up/lib")
        self.host.answers["/repos/alice/lib"]["has_issues"] = True
        self.host.served("alice/lib")

    def test_epc_clone_fork_builds_a_workspace_holding_the_users_fork_as_origin_upstream_listed(
        self,
    ) -> None:
        upstream, fork = "https://github.com/up/lib.git", "https://github.com/alice/lib.git"
        self.clone("--fork", upstream, "--dir", "ws")
        ws = self.outside / "ws"
        lib = ws / "main" / "lib"
        # The config holds each URL as git reads it, insteadOf applied.
        self.assertEqual(
            self.config(ws)["repos"],
            {
                "lib": {
                    "remotes": {
                        "origin": f"{self.github}/alice/lib.git",
                        "upstream": f"{self.github}/up/lib.git",
                    }
                }
            },
        )
        self.assertEqual(git("config", "remote.origin.url", cwd=lib), fork)
        self.assertEqual(git("config", "remote.upstream.url", cwd=lib), upstream)
        self.assertEqual(
            git("rev-parse", "refs/remotes/upstream/main", cwd=lib),
            git("rev-parse", "HEAD", cwd=lib),
        )

    def test_the_release_that_an_upstream_pins_runs_epc_clone_fork_ahead_of_the_fork(self) -> None:
        source = self.remote({"version": "v0.9.0"}, name="tool")
        shutil.copytree(source, self.github / "up" / "tool.git")
        self.host.repo("up/tool")
        self.host.forkable("up/tool", "alice/tool")
        args = ("--fork", "https://github.com/up/tool.git", "--dir", "ws")
        self.assertEqual(self.clone(*args).stdout, f"v0.9.0 clone {' '.join(args)}\n")
        self.assertNotIn("/repos/alice/tool", self.host.answers)
        self.assertFalse((self.outside / "ws").exists())

    def test_epc_clone_fork_refuses_in_an_agent_session_and_sends_no_request(self) -> None:
        upstream, env = "https://github.com/up/lib.git", self.env
        for name in ("EPICYCLE_AGENT", "CLAUDECODE", "CODEX_THREAD_ID"):
            with self.subTest(name):
                self.env = {**env, name: "1"}
                self.assertIn(
                    f"the user runs `epc clone --fork {upstream} --dir ws`",
                    self.refused("--fork", upstream, "--dir", "ws"),
                )
                self.assertEqual(self.host.authorizations, [])
                self.assertFalse((self.outside / "ws").exists())
        self.env = env
        self.clone("https://github.com/alice/lib.git", "--dir", "held")
        self.env = {**env, "CLAUDECODE": "1"}
        self.assertIn(
            f"run `epc repo add --fork {upstream}`",
            self.refused("--fork", upstream, cwd=self.outside / "held"),
        )

    def test_epc_clone_fork_into_a_workspace_listing_the_fork_with_no_upstream_names_repo_add_fork(
        self,
    ) -> None:
        upstream, fork = "https://github.com/up/lib.git", "https://github.com/alice/lib.git"
        self.clone(fork, "--dir", "ws")
        ws = (self.outside / "ws").resolve()
        before = (ws / "epicycle.json").read_text()
        self.assertEqual(
            self.refused("--fork", upstream, "--dir", "ws"),
            f"epc clone: {ws} holds lib from {self.github}/alice/lib.git listing no upstream; "
            f"run `epc repo add --fork {upstream}` there\n",
        )
        self.assertEqual((ws / "epicycle.json").read_text(), before)


if __name__ == "__main__":
    unittest.main()
