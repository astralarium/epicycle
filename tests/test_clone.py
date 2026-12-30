"""epc clone (bin/epc, lib/epicycle/clone.py): a workspace built from a remote."""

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
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import git_reporting
from test_epicycle import release_epc
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle.git import Failure  # noqa: E402
from epicycle.git import git as kit_git  # noqa: E402

SETUP = 'echo "setup $(pwd -P)" >>"$KIT_TEST_LOG"'


# setUpModule's folder, and release_epc's epc.
TMP: Path
EPC: Path


def setUpModule() -> None:
    global TMP, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-clone-test.")).resolve()
    EPC = release_epc(TMP)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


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
            KIT_TEST_LOG=str(self.log),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()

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

    def configured(self, version: str = "v0.10.0") -> Path:
        return self.remote(
            {
                "minimum_version": version,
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
        remote = self.configured()
        result = self.run_clone(remote, env=git_reporting(self.dir / "old-git", self.env))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr, "epc clone: needs git 2.54 or later; found git 2.53.0\n")
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_refuses_when_no_git_is_on_path_naming_it(self) -> None:
        remote = self.configured()
        empty = self.dir / "no-git"
        empty.mkdir()
        result = self.run_clone(remote, env=dict(self.env, PATH=str(empty)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(
            result.stderr, "epc clone: needs git 2.54 or later; found no git on PATH\n"
        )
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_builds_a_set_up_workspace(self) -> None:
        remote = self.configured()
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
            self.assertEqual(self.config(ws), {"repos": {"app": {"remotes": {"origin": origin}}}})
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

    def test_epc_clone_of_a_repo_holding_no_epicycle_json_by_an_epc_that_is_no_release_writes_the_kits_hooks_and_the_harness(
        self,
    ) -> None:
        run(CHECKOUT_EPC, "clone", self.remote(), "--dir", "ws", cwd=self.outside, env=self.env)
        ws = self.outside / "ws"
        self.assertEqual(hooks.problems(ws / "main" / "app"), [])
        self.assertTrue((ws / "AGENTS.md").is_file())

    def test_epc_clone_writes_the_kits_hooks_beside_the_repos_own_and_leaves_those(self) -> None:
        template = self.dir / "template"
        (template / "hooks").mkdir(parents=True)
        (template / "config").write_text("[core]\n\thooksPath = .githooks\n")
        own = "#!/bin/sh\necho own\n"
        (template / "hooks" / "pre-commit").write_text(own)
        self.clone(self.configured(), env=dict(self.env, GIT_TEMPLATE_DIR=str(template)))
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
                    "check": "true",
                    "checkout": {"setup": setup},
                }
            ),
            "--dir",
            "ws",
        )
        main = self.outside / "ws" / "main" / "app"
        self.assertEqual(self.gh_resolved(main), ["remote.origin.gh-resolved base"])

    def test_the_command_a_clone_whose_setup_fails_names_runs_once_the_setup_passes(self) -> None:
        # The setup passes once the log exists.
        remote = self.remote({"checkout": {"setup": 'test -f "$KIT_TEST_LOG"'}})
        here = self.outside / "here"
        here.mkdir()
        for args, cwd, named in (
            (("--dir", "ws"), self.outside, f"epc clone {remote} --dir ws"),
            (("--dir", "."), here, f"epc repo add {remote}"),
        ):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                refused = self.refused(remote, *args, cwd=cwd)
                self.assertIn(f"run `{named}` again", refused)
                self.log.touch()
                run(sys.executable, "-B", EPC, *shlex.split(named)[1:], cwd=cwd, env=self.env)

    def test_the_commands_a_clone_into_a_workspace_names_quote_a_path_with_a_space(self) -> None:
        folder = self.dir / "a folder"
        folder.mkdir()
        for name in ("app", "lib"):
            shutil.copytree(self.remote(name=name), folder / f"{name}.git")
        app, lib = (str(folder / f"{name}.git") for name in ("app", "lib"))
        self.clone(app, "--dir", "ws")
        for case, args, words in (
            ("a repo it does not list", (lib,), [lib]),
            ("a repo listed with no upstream", ("--fork", app), ["--fork", app]),
        ):
            with self.subTest(case):
                refused = self.refused(*args, "--dir", "ws")
                command = refused.split("`")[1]
                self.assertEqual(shlex.split(command), ["epc", "repo", "add", *words])

    def test_epc_in_a_workspace_refuses_another_one_and_another_origin(self) -> None:
        remote = self.configured()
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
                self.assertIn(str(ws.resolve()), result.stderr)
                self.assertIn("`epc repo add <url>`", result.stderr)
                self.assertEqual(snapshot(ws), before)
        with self.subTest("clone of another origin into its folder"):
            refused = self.refused(other)
            for value in (ws, origin, other):
                self.assertIn(str(value), refused)
            self.assertEqual(snapshot(ws), before)

    def test_epc_init_by_an_epc_that_is_no_release_builds_an_empty_workspace_with_its_harness(
        self,
    ) -> None:
        run(CHECKOUT_EPC, "init", "ws", cwd=self.outside, env=self.env)
        ws = self.outside / "ws"
        self.assertEqual(self.config(ws), {"repos": {}})
        for harness in ("AGENTS.md", "CLAUDE.md", ".claude"):
            with self.subTest(harness=harness):
                self.assertTrue((ws / harness).exists())
        with self.subTest("a second init there names the workspace once"):
            again = run(CHECKOUT_EPC, "init", cwd=ws, env=self.env, check=False)
            self.assertEqual(again.returncode, 1, again.stdout)
            self.assertEqual(again.stderr.count(str(ws)), 1, again.stderr)
            self.assertIn("run `epc repo add <url>`", again.stderr)

    def test_epc_init_and_clone_write_the_login_of_gh_into_the_config_they_make(self) -> None:
        remote = self.configured()
        tools = self.dir / "tools"
        tools.mkdir()
        with HostStub() as host:
            host.cli(tools)
            path = f"{tools}{os.pathsep}{self.env['PATH']}"
            env = dict(self.env, **host.env(), PATH=path)
            for command, args, name in (("init", "ws", "ws"), ("clone", remote, "app")):
                with self.subTest(command=command):
                    said = run(
                        sys.executable, "-B", EPC, command, args, cwd=self.outside, env=env
                    ).stdout
                    ws = self.outside / name
                    self.assertEqual(next(iter(self.config(ws).items())), ("user", "alice"))
                    (line,) = [line for line in said.splitlines() if "alice" in line]
                    self.assertIn(str(ws.resolve() / "epicycle.json"), line)

    def test_epc_init_with_github_out_of_reach_names_the_user_field_and_its_file(self) -> None:
        # ENV's API address refuses the connection.
        env = dict(self.env, GH_TOKEN="token")
        said = run(sys.executable, "-B", EPC, "init", "ws", cwd=self.outside, env=env).stdout
        ws = self.outside / "ws"
        self.assertEqual(self.config(ws), {"repos": {}})
        (line,) = [line for line in said.splitlines() if '"user": ' in line]
        self.assertIn(str(ws.resolve() / "epicycle.json"), line)

    def test_epc_clone_of_several_urls_builds_one_workspace_holding_each(self) -> None:
        app = self.configured()
        lib = self.remote({"checkout": {"setup": SETUP}}, name="lib")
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
            },
        )
        before = snapshot(ws)
        self.log.unlink()
        self.clone(app, "--dir", "ws")
        self.assertEqual(snapshot(ws), before)
        self.assertEqual(
            self.log.read_text().splitlines(),
            [f"setup {ws / 'main' / 'app'}", f"setup {ws / 'main' / 'tools'}"],
        )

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
        app, lib = self.configured(), self.remote(name="lib")
        for flags in ((), ("--fork",)):
            with self.subTest(flags=flags):
                named = shlex.join(["epc", "clone", *flags, str(app), str(lib)])
                self.assertIn(f"run `{named} --dir <dir>`", self.refused(*flags, app, lib))
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_of_a_repo_that_needs_a_newer_epc_leaves_nothing_behind(self) -> None:
        remote = self.remote({"minimum_version": "v0.11.0", "other": 1})
        stderr = self.refused(remote, "--dir", "ws")
        self.assertRegex(stderr, r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`")
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_a_failed_epc_clone_keeps_what_something_else_wrote_into_the_folder_meanwhile(
        self,
    ) -> None:
        real = shutil.which("git", path=self.env["PATH"])
        assert real is not None
        tools = self.dir / "tools"
        tools.mkdir()
        (tools / "git").write_text(
            '#!/bin/sh\ncase "$*" in *absent.git*) echo mine >"$KIT_TEST_NOTE";; esac\n'
            f'exec {shlex.quote(real)} "$@"\n'
        )
        (tools / "git").chmod(0o755)
        app = self.remote()
        for name, note in (("root", "notes.md"), ("main", "main/notes.md"), ("empty", "")):
            with self.subTest(name):
                ws = self.outside / name
                path = os.pathsep.join((str(tools), self.env["PATH"]))
                env = dict(
                    self.env, PATH=path, KIT_TEST_NOTE=str(ws / note) if note else os.devnull
                )
                result = self.run_clone(app, self.dir / "absent.git", "--dir", name, env=env)
                self.assertEqual(result.returncode, 1, result.stdout)
                left = [p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file()]
                self.assertEqual(left, [note] if note else [])
                self.assertEqual(ws.exists(), bool(note))

    def test_a_failure_after_git_cloned_a_repo_leaves_no_clone(self) -> None:
        app, lib = self.remote(), self.remote(name="lib")
        self.clone(app, "--dir", "held")
        env = dict(
            self.env,
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="clone.defaultRemoteName",
            GIT_CONFIG_VALUE_0="up",
        )
        failed = self.run_clone(app, "--dir", "ws", env=env)
        self.assertEqual(failed.returncode, 1, failed.stdout)
        self.assertFalse((self.outside / "ws").exists())
        held = self.outside / "held"
        added = run(sys.executable, "-B", EPC, "repo", "add", lib, cwd=held, env=env, check=False)
        self.assertEqual(added.returncode, 1, added.stdout)
        self.assertEqual([p.name for p in (held / "main").iterdir()], ["app"])

    @unittest.skipIf(os.geteuid() == 0, "root writes any folder")
    def test_epc_sync_without_write_access_to_the_workspace_prints_one_line(self) -> None:
        self.clone(self.remote(), "--dir", "ws")
        ws = self.outside / "ws"
        (ws / "AGENTS.md").unlink()
        ws.chmod(0o555)
        self.addCleanup(ws.chmod, 0o755)
        result = run(sys.executable, "-B", EPC, "sync", cwd=ws, env=self.env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stderr, rf"\Aepc sync: Permission denied: {ws}/[^\n]+\n\Z")

    def test_epc_clone_refuses_a_repo_name_opening_with_a_dot_and_creates_nothing(self) -> None:
        remote = self.remote(name=".dotfiles")
        refused = self.refused(remote)
        self.assertIn(f"'.dotfiles' from {remote}", refused)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_epc_clone_refuses_a_path_holding_a_file(self) -> None:
        (self.outside / "ws").write_text("a file\n")
        refused = self.refused(self.configured(), "--dir", "ws")
        self.assertIn(str(self.outside.resolve() / "ws"), refused)
        self.assertIn("`--dir`", refused)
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
        self.assertIn(
            "refs/epicycle/sent/", git("config", "--get-all", "remote.origin.fetch", cwd=lib)
        )
        self.assertEqual(
            git("rev-parse", "refs/remotes/upstream/main", cwd=lib),
            git("rev-parse", "HEAD", cwd=lib),
        )

    def test_epc_clone_fork_of_a_repo_that_needs_a_newer_epc_writes_nothing(self) -> None:
        source = self.remote({"minimum_version": "v0.11.0", "other": 1}, name="tool")
        shutil.copytree(source, self.github / "up" / "tool.git")
        self.host.repo("up/tool")
        self.host.forkable("up/tool", "alice/tool")
        said = self.refused("--fork", "https://github.com/up/tool.git", "--dir", "ws")
        self.assertRegex(said, r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`")
        self.assertEqual(self.host.writes, [])
        self.assertFalse((self.outside / "ws").exists())

    def test_epc_clone_fork_refuses_in_an_agent_session_and_sends_no_request(self) -> None:
        upstream, env = "https://github.com/up/lib.git", self.env
        for name in ("EPICYCLE_AGENT", "CLAUDECODE"):
            with self.subTest(name):
                self.env = {**env, name: "1"}
                self.assertIn(
                    f"ask the user to run `epc clone --fork {upstream} --dir ws`",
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
        refused = self.refused("--fork", upstream, "--dir", "ws")
        for value in (
            ws,
            f"{self.github}/alice/lib.git",
            f"`epc repo add --fork {upstream}`",
        ):
            self.assertIn(str(value), refused)
        self.assertEqual((ws / "epicycle.json").read_text(), before)


if __name__ == "__main__":
    unittest.main()
