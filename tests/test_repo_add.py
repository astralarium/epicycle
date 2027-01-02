"""epc repo add: a repo joining a workspace."""

from __future__ import annotations

import contextlib
import io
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
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import Literal
from unittest import mock

from hoststub import HostStub
from hoststub import Json
from kit import ENV
from kit import SETUP
from kit import git
from kit import overtaken
from kit import release_epc
from kit import run
from kit import snapshot
from kit import unstamped

from epicycle import agent
from epicycle import clone
from epicycle import hooks
from epicycle.git import Failure

UPSTREAM = "https://github.com/up/lib.git"
FORK = "https://github.com/alice/lib.git"
# The user's token; the stub's token user is alice.
USER_TOKEN = "usertoken"


# setUpModule's folder, and release_epc's epc.
TMP: Path
EPC: Path


def setUpModule() -> None:
    global TMP, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-repo-add-test.")).resolve()
    EPC = release_epc(TMP)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class RepoAddCase(unittest.TestCase):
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
        self.ws = self.outside / "ws"

    def remote(
        self,
        name: str,
        adopted: bool = True,
        config: Mapping[str, object] | None = None,
        files: Sequence[str] = (),
    ) -> Path:
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if adopted or config is not None:
            (source / "epicycle.json").write_text(
                json.dumps(
                    config
                    if config is not None
                    else {
                        "minimum_version": "v0.10.0",
                        "check": "true",
                        "checkout": {"setup": SETUP},
                    }
                )
            )
        (source / "README.md").write_text(f"# {name}\n")
        (source / ".gitignore").write_text("*.log\n")
        for path in files:
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            (source / path).write_text("{}\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def epc(self, *args: object, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = run(sys.executable, "-B", EPC, *args, cwd=cwd, env=self.env, check=False)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def workspace(self, *names: str) -> Path:
        self.epc("clone", self.remote(names[0]), "--dir", "ws", cwd=self.outside)
        for name in names[1:]:
            self.epc("repo", "add", self.remote(name), cwd=self.ws)
        return self.ws

    def refused(self, *args: object, cwd: Path) -> str:
        result = self.epc("repo", "add", *args, cwd=cwd, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def config(self) -> dict[str, Any]:
        return json.loads((self.ws / "epicycle.json").read_text())

    def misplaced_in(self, ws: Path, at: str, remote: Path | str) -> Path:
        """A clone of remote at ws/at with a commit of its own."""
        run("git", "clone", "-q", remote, ws / at, cwd=self.dir)
        git("commit", "-q", "--allow-empty", "-m", "fix: mine", cwd=ws / at)
        return ws / at

    def take_steps(self, out: str, folder: Path, ws: Path, **given: object) -> None:
        """Runs in ws each command of the one line of out on folder;
        given: what stands for each <lent> and <url> of the commands."""
        [line] = [found for found in out.splitlines() if str(folder) in found]
        for command in re.findall("`([^`]*)`", line):
            command = command.replace("<path of each worktree>", str(given.get("lent")))
            words = shlex.split(command.replace("<url>", str(given.get("url"))))
            if words[0] == "epc":
                self.epc(*words[1:], cwd=ws)
            else:
                run(*words, cwd=ws)


class RepoAddTest(RepoAddCase):
    def test_epc_clone_and_repo_add_name_the_agent_settings_a_repo_has(self) -> None:
        skill = ".claude/skills/own/SKILL.md"
        app = self.remote("app", files=(".claude/settings.json", skill))
        lib = self.remote("lib", files=(".mcp.json",))
        for args, cwd, named in (
            (
                ("clone", app, "--dir", "ws"),
                self.outside,
                f"app's .claude/settings.json to {self.ws}/.claude/settings.local.json:",
            ),
            (("repo", "add", lib), self.ws, f"lib's .mcp.json to {self.ws}:"),
            (("repo", "add", self.remote("web", files=(skill,))), self.ws, None),
        ):
            with self.subTest(args):
                out = self.epc(*args, cwd=cwd).stdout
                lines = [line for line in out.splitlines() if "the workspace needs" in line]
                self.assertEqual(len(lines), int(named is not None), out)
                if named:
                    self.assertIn(named, lines[0])

    def test_epc_repo_add_clones_the_new_repo_beside_the_first_and_a_rerun_changes_nothing(
        self,
    ) -> None:
        ws = self.workspace("app")
        app_remote = self.config()["repos"]["app"]["remotes"]["origin"]
        lib_remote = self.remote("lib")
        self.epc("repo", "add", lib_remote, cwd=ws)
        lib = ws / "main" / "lib"
        with self.subTest("the new repo is cloned, and no setup runs"):
            self.assertTrue((lib / ".git").is_dir())
            self.assertEqual((lib / "README.md").read_text(), "# lib\n")
            self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "lib"])
            self.assertFalse(self.log.exists())
        with self.subTest("the workspace config lists it"):
            self.assertEqual(
                self.config(),
                {
                    "repos": {
                        "app": {"remotes": {"origin": app_remote}},
                        "lib": {"remotes": {"origin": str(lib_remote)}},
                    },
                },
            )
        with self.subTest("a second add changes no file and says the repo is listed"):
            before = snapshot(self.outside)
            out = self.epc("repo", "add", lib_remote, cwd=lib).stdout
            self.assertEqual(snapshot(self.outside), before)
            self.assertIn(f"lists lib already, with its checkout {lib}", out)
            self.assertNotIn("names the setup", out)

    def test_epc_repo_add_clones_the_new_repo_and_a_missing_checkout_and_keeps_the_present(
        self,
    ) -> None:
        ws = self.workspace("app", "lib")
        app, lib = (self.config()["repos"][name]["remotes"]["origin"] for name in ("app", "lib"))
        shutil.rmtree(ws / "main" / "lib")
        (ws / "main" / "app" / "mine.txt").write_text("mine\n")
        before = snapshot(ws / "main" / "app")
        docs = self.remote("docs", adopted=False)
        (ws / "main" / "lib").mkdir()
        refused = self.refused(app, lib, docs, cwd=ws)
        self.assertIn(str(ws / "main" / "lib"), refused)
        self.assertFalse((ws / "main" / "docs").exists())
        (ws / "main" / "lib").rmdir()
        out = self.epc("repo", "add", app, lib, docs, cwd=ws).stdout
        self.assertEqual(snapshot(ws / "main" / "app"), before)
        self.assertIn(f"lists app already, with its checkout {ws / 'main' / 'app'}", out)
        for name in ("lib", "docs"):
            self.assertTrue((ws / "main" / name / ".git").is_dir(), name)

    def unlisted(self, ws: Path, origin: object = None) -> Path:
        """main/extra, a clone of lib.git with a commit of its own; origin, where given, set."""
        extra = ws / "main" / "extra"
        run("git", "clone", "-q", self.remote("lib"), extra, cwd=self.dir)
        git("commit", "-q", "--allow-empty", "-m", "fix: mine", cwd=extra)
        if origin:
            git("remote", "set-url", "origin", origin, cwd=extra)
        return extra

    def test_the_epc_repo_add_that_epc_sync_names_lists_an_unlisted_clone_and_clones_nothing(
        self,
    ) -> None:
        ws = self.workspace("app")
        lib = self.dir / "lib.git"
        secret = "https://alice:s3cret@github.com/acme/extra.git"
        for origin, named in (
            (None, f"extra={lib}"),
            (secret, "https://github.com/acme/extra.git"),
        ):
            with self.subTest(named=named):
                extra = self.unlisted(ws, origin)
                head = git("rev-parse", "HEAD", cwd=extra)
                out = self.epc("sync", cwd=ws)
                command = shlex.join(["epc", "repo", "add", named])
                self.assertIn(f"`{command}`", out.stdout)
                added = self.epc(*shlex.split(command)[1:], cwd=ws)
                self.assertNotIn("cloning", added.stdout)
                self.assertNotIn("s3cret", out.stdout + out.stderr + added.stdout + added.stderr)
                self.assertNotIn("s3cret", (ws / "epicycle.json").read_text())
                self.assertEqual(
                    self.config()["repos"]["extra"]["remotes"]["origin"],
                    named.removeprefix("extra="),
                )
                self.assertEqual(git("rev-parse", "HEAD", cwd=extra), head)
                shutil.rmtree(extra)
                shutil.rmtree(lib)
                shutil.rmtree(self.dir / "lib-source")
                config = self.config()
                del config["repos"]["extra"]
                (ws / "epicycle.json").write_text(json.dumps(config))

    def test_the_steps_for_a_misplaced_clone_end_with_it_listed_and_named_no_more(self) -> None:
        app, lib, web = (self.remote(name) for name in ("app", "lib", "web"))
        rewritten = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.dir}/.insteadOf",
            "GIT_CONFIG_VALUE_0": "gh:",
        }
        self.env.update(rewritten)
        # (the clone's place, its remote, the URL typed for it,
        # the command whose line on it is followed, the name it is listed by)
        for number, (at, remote, typed, said, name) in enumerate(
            (
                ("lib", lib, lib, "sync", "lib"),
                ("feat/x/lib", lib, lib, "repo add", "lib"),
                ("feat/x/copy", app, app, "sync", "app"),
                ("feat/x/old", lib, lib, "repo add", "lib"),
                ("feat/x/old", lib, lib, "sync", "old"),
                ("lib", lib, "gh:lib.git", "repo add", "lib"),
            )
        ):
            with self.subTest(at, typed=str(typed)):
                ws = self.outside / f"ws{number}"
                self.epc("clone", app, "--dir", ws, cwd=self.outside)
                if remote == app:
                    shutil.rmtree(ws / "main" / "app")
                folder = self.misplaced_in(ws, at, remote)
                git("remote", "set-url", "origin", typed, cwd=folder)
                head = git("rev-parse", "HEAD", cwd=folder)
                lent = self.dir / f"lent{number}"
                git("worktree", "add", "-q", "-b", "lent", lent, cwd=folder)
                synced = self.epc("sync", cwd=ws).stdout
                converted = self.epc("convert", cwd=folder, check=False)
                self.assertIn(f"mv {folder} ", converted.stderr)
                before = snapshot(self.outside)
                refused = self.refused(typed, web, cwd=ws)
                self.assertEqual(snapshot(self.outside), before)
                self.take_steps(synced if said == "sync" else refused, folder, ws, lent=lent)
                if said == "sync":
                    self.epc("repo", "add", web, cwd=ws)
                self.assertNotIn(str(folder), self.epc("sync", cwd=ws).stdout)
                self.assertEqual(git("rev-parse", "HEAD", cwd=ws / "main" / name), head)
                self.assertEqual(git("status", "--porcelain", cwd=lent), "")
                listed = json.loads((ws / "epicycle.json").read_text())["repos"]
                self.assertLessEqual({name, "web"}, set(listed))

    def test_the_steps_for_two_misplaced_clones_work_in_a_workspace_without_main(self) -> None:
        ws = self.outside / "ws"
        ws.mkdir()
        self.epc("init", cwd=ws)
        # One has no origin, and the folder name of the other is no repo name.
        bare, spaced = (
            self.misplaced_in(ws, at, self.remote(name))
            for at, name in (("lib", "lib"), ("my web", "web"))
        )
        git("config", "--unset", "remote.origin.url", cwd=bare)
        out = self.epc("sync", cwd=ws).stdout
        self.assertNotIn(f"mv {bare} ", out)
        self.take_steps(out, bare, ws, url=self.dir / "lib.git")
        out = self.epc("sync", cwd=ws).stdout
        for folder in (bare, spaced):
            self.take_steps(out, folder, ws)
        self.assertEqual(
            set(json.loads((ws / "epicycle.json").read_text())["repos"]), {"lib", "web"}
        )
        self.assertNotIn(" clone ", self.epc("sync", cwd=ws).stdout)

    def test_a_clone_is_never_moved_to_a_place_that_is_taken(self) -> None:
        app, lib, web = (self.remote(name) for name in ("app", "lib", "web"))
        # (case, the clones, the first of which gets no mv, whether app's checkout is there)
        for number, (case, clones, has_app) in enumerate(
            (
                ("a folder of main/", {"lib": lib, "main/lib": web}, True),
                ("two clones of one name", {"lib": lib, "feat/lib": web}, True),
                ("two clones of one origin", {"lib": lib, "copy": lib}, True),
                ("a listed repo's name in another case", {"App": lib}, False),
                ("a listed repo's origin", {"copy": app}, True),
                ("an unlisted checkout's origin", {"lib": lib, "main/other": lib}, True),
            )
        ):
            with self.subTest(case):
                ws = self.outside / f"ws{number}"
                self.epc("clone", app, "--dir", ws, cwd=self.outside)
                if not has_app:
                    shutil.rmtree(ws / "main" / "app")
                held, *_ = [self.misplaced_in(ws, at, remote) for at, remote in clones.items()]
                # An agent's sync does not restore the missing checkout.
                env = self.env if has_app else {**self.env, "EPICYCLE_AGENT": "1"}
                with mock.patch.object(self, "env", env):
                    out = self.epc("sync", cwd=ws, check=has_app).stdout
                self.assertIn(str(held), out)
                self.assertNotIn(f"mv {held} ", out)

    def test_a_missing_checkout_whose_place_a_folder_takes_is_named_beside_its_clone(self) -> None:
        ws = self.workspace("app")
        origin = git("remote", "get-url", "origin", cwd=ws / "main" / "app")
        shutil.rmtree(ws / "main" / "app")
        (ws / "main" / "app").mkdir()
        (ws / "main" / "app" / "notes").write_text("mine\n")
        folder = self.misplaced_in(ws, "app", Path(origin))
        synced = self.epc("sync", cwd=ws, check=False)
        self.assertIn(str(folder), synced.stdout)
        self.assertIn(str(ws / "main" / "app"), synced.stderr)

    def test_a_folder_that_is_in_its_place_gets_no_line(self) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")
        git("worktree", "add", "-q", "-b", "look", ws / "look", cwd=ws / "main" / "app")
        (ws / "proj").mkdir()
        (ws / "proj" / "epicycle.json").write_text("{}\n")
        places = ("main/app/inner", ".kept/lib", "proj/main/lib")
        inside = [self.misplaced_in(ws, at, lib) for at in places]
        out = self.epc("sync", cwd=ws).stdout
        for folder in (ws / "look", *inside):
            self.assertNotIn(str(folder), out)
        self.epc("repo", "add", lib, cwd=ws)

    def test_epc_repo_add_never_removes_a_clone_that_was_in_place(self) -> None:
        ws = self.workspace("app")
        extra = self.unlisted(ws)
        named = f"extra={self.dir / 'lib.git'}"
        before = snapshot(extra)
        config = ws / "epicycle.json"
        listed = config.read_text()
        with self.subTest("another origin"):
            self.refused(f"extra={self.remote('web')}", cwd=ws)
        with self.subTest("a second URL that cannot be cloned"):
            self.refused(named, self.dir / "none.git", cwd=ws)
        with self.subTest("a config that cannot be written"):
            config.chmod(0o444)
            self.refused(named, self.remote("docs"), cwd=ws)
            config.chmod(0o644)
            self.assertFalse((ws / "main" / "docs").exists())
        self.assertEqual(snapshot(extra), before)
        self.assertEqual(config.read_text(), listed)
        clone_of_lib = self.dir / "elsewhere"
        run("git", "clone", "-q", self.dir / "lib.git", clone_of_lib, cwd=self.dir)
        shutil.rmtree(extra)
        # Each would be listed by its origin alone; --fork reads no host for these repos.
        upstream = "https://github.com/up/lib.git"
        for case, args, place in (
            ("a link", (named,), lambda: extra.symlink_to(clone_of_lib)),
            (
                "a linked worktree",
                (named,),
                lambda: git("worktree", "add", "-q", "-b", "look", extra, cwd=clone_of_lib),
            ),
            (
                "a clone with --fork",
                ("--fork", f"extra={upstream}"),
                lambda: (
                    run("git", "clone", "-q", self.dir / "lib.git", extra, cwd=self.dir),
                    git("remote", "set-url", "origin", upstream, cwd=extra),
                ),
            ),
        ):
            with self.subTest(case):
                place()
                before = snapshot(self.outside)
                self.assertIn(str(extra), self.refused(*args, cwd=ws))
                self.assertEqual(snapshot(self.outside), before)
                if extra.is_symlink():
                    extra.unlink()
                else:
                    shutil.rmtree(extra)
                    git("worktree", "prune", cwd=clone_of_lib)

    def test_epc_repo_add_keeps_no_clone_whose_folder_differs_in_case(self) -> None:
        ws = self.workspace("app")
        remote = self.remote("lib")
        run("git", "clone", "-q", remote, ws / "main" / "Lib", cwd=self.dir)
        if not (ws / "main" / "lib").exists():
            self.skipTest("a case-sensitive filesystem")
        before = snapshot(self.outside)
        self.assertIn(str(ws.resolve() / "main" / "lib"), self.refused(remote, cwd=ws))
        self.assertEqual(snapshot(self.outside), before)

    def test_a_kept_clone_with_relative_remotes_is_listed_by_their_absolute_paths(self) -> None:
        ws = self.workspace("app")
        extra = self.unlisted(ws)
        lib, mirror = self.dir / "lib.git", self.remote("mirror")
        git("remote", "set-url", "origin", os.path.relpath(lib, extra), cwd=extra)
        git("remote", "add", "mirror", os.path.relpath(mirror, extra), cwd=extra)
        home = self.dir / "home"
        home.mkdir()
        self.env = dict(self.env, HOME=str(home))
        run("git", "clone", "-q", "--bare", lib, home / "own.git", cwd=self.dir)
        git("remote", "add", "own", "~/own.git", cwd=extra)
        command = shlex.join(["epc", "repo", "add", f"extra={lib}"])
        self.assertIn(f"`{command}`", self.epc("sync", cwd=ws).stdout)
        rerun = shlex.split(command)[1:]
        self.epc(*rerun, cwd=ws)
        remotes = {"origin": str(lib), "mirror": str(mirror), "own": str(home / "own.git")}
        self.assertEqual(self.config()["repos"]["extra"]["remotes"], remotes)
        self.epc(*rerun, cwd=ws)
        self.assertNotIn(str(extra), self.epc("sync", cwd=ws).stdout)
        shutil.rmtree(extra)
        self.epc(*rerun, cwd=ws)
        for remote, url in remotes.items():
            self.assertEqual(git("remote", "get-url", remote, cwd=extra), url)

    def test_a_relative_url_of_the_config_is_read_from_the_workspaces_folder(self) -> None:
        ws = self.workspace("app")
        config, up = self.config(), self.remote("up")
        remotes = config["repos"]["app"]["remotes"]
        origin = Path(remotes["origin"])
        remotes.update(origin=os.path.relpath(origin, ws), upstream=os.path.relpath(up, ws))
        (ws / "epicycle.json").write_text(json.dumps(config))
        primary = ws / "main" / "app"
        said = self.epc("repo", "add", origin, cwd=primary).stdout
        self.assertIn(str(primary), said)
        other = self.outside / "other"
        run("git", "clone", "-q", origin, other, cwd=self.dir)
        converted = self.epc("convert", other, "--dir", ws, cwd=self.outside, check=False)
        self.assertIn(f"git -C {primary} fetch {other} ", converted.stderr)
        shutil.rmtree(primary)
        self.epc("repo", "add", origin, cwd=ws)
        self.assertEqual(git("remote", "get-url", "upstream", cwd=primary), str(up))

    def test_epc_repo_add_of_two_repos_names_each_url_before_the_clones_are_done(self) -> None:
        ws = self.workspace("app")
        urls = [self.remote("lib"), self.remote("docs")]
        lines = self.epc("repo", "add", *urls, cwd=ws).stdout.splitlines()
        done = next(i for i, line in enumerate(lines) if line.startswith("epc: cloned "))
        for url in urls:
            self.assertIn(f"epc: cloning {url}", lines[:done])

    def test_epc_repo_add_of_a_url_git_cannot_clone_leaves_the_workspace_as_it_was(self) -> None:
        ws = self.workspace("app")
        before = snapshot(self.outside)
        self.assertIn("git clone", self.refused(self.dir / "absent.git", cwd=ws))
        # Only ws/main changes its mtime: the run's own folder came and went.
        self.assertEqual(unstamped(snapshot(self.outside), "ws/main"), unstamped(before, "ws/main"))

    def test_a_clone_killed_as_it_writes_leaves_no_checkout_and_the_command_then_succeeds(
        self,
    ) -> None:
        stub = self.dir / "stub" / "git"
        stub.parent.mkdir()
        real = shlex.quote(str(shutil.which("git")))
        # The clone of a killed-<n>.git writes its files, then the run dies.
        stub.write_text(
            f'#!/bin/sh\ncase " $* " in *" clone "*/killed-*.git*) {real} "$@"; '
            "kill -KILL $PPID; sleep 1; exit 1;; esac\n"
            f'exec {real} "$@"\n'
        )
        stub.chmod(0o755)
        plain = self.env
        stubbed = dict(plain, PATH=f"{stub.parent}{os.pathsep}{plain['PATH']}")
        ws = self.workspace("app")
        added, synced, new = (self.remote(f"killed-{n}") for n in range(3))
        config = self.config()
        config["repos"]["killed-1"] = {"remotes": {"origin": str(synced)}}
        for args, cwd, target in (
            (("repo", "add", added), ws, ws / "main" / "killed-0"),
            (("sync",), ws, ws / "main" / "killed-1"),
            (("clone", new, "--dir", "new"), self.outside, self.outside / "new/main/killed-2"),
        ):
            with self.subTest(args[0]):
                if args == ("sync",):
                    (ws / "epicycle.json").write_text(json.dumps(config))
                self.env = stubbed
                killed = self.epc(*args, cwd=cwd, check=False)
                self.assertEqual(killed.returncode, -9, killed.stdout + killed.stderr)
                self.assertFalse(target.exists())
                self.env = plain
                self.epc(*args, cwd=cwd)
                self.assertEqual(git("status", "--porcelain", cwd=target), "")

    def test_the_clones_that_a_killed_run_left_stay_and_hinder_no_run(self) -> None:
        ws = self.workspace("app")
        left = ws / "main" / ".cloning-left"
        run("git", "clone", "-q", self.remote("lib"), left / "lib", cwd=self.dir)
        before = snapshot(left)
        self.assertNotIn(left.name, self.epc("sync", cwd=ws).stdout)
        self.epc("repo", "add", self.remote("docs"), cwd=ws)
        self.assertEqual(snapshot(left), before)
        self.assertEqual(
            sorted(found.name for found in (ws / "main").iterdir()), [left.name, "app", "docs"]
        )

    def test_a_folder_that_appears_in_the_place_of_a_clone_is_kept(self) -> None:
        ws = self.workspace("app")
        lib, left = self.remote("lib"), ws / "main" / "lib"
        stub = self.dir / "stub" / "git"
        stub.parent.mkdir()
        real = shlex.quote(str(shutil.which("git")))
        # Another run fills main/lib while this one clones.
        stub.write_text(
            f'#!/bin/sh\ncase " $* " in *" clone "*) mkdir -p {shlex.quote(str(left))} && '
            f"echo mine >{shlex.quote(str(left / 'file'))};; esac\n"
            f'exec {real} "$@"\n'
        )
        stub.chmod(0o755)
        self.env = dict(self.env, PATH=f"{stub.parent}{os.pathsep}{self.env['PATH']}")
        self.assertIn(str(left), self.refused(lib, cwd=ws))
        self.assertEqual([p.name for p in left.iterdir()], ["file"])
        self.assertEqual(list(self.config()["repos"]), ["app"])

    def test_a_restore_keeps_the_checkout_where_another_remote_cannot_be_fetched(self) -> None:
        ws = self.workspace("app", "lib")
        config, lib = self.config(), ws / "main" / "lib"
        config["repos"]["lib"]["remotes"]["upstream"] = str(self.dir / "gone.git")
        (ws / "epicycle.json").write_text(json.dumps(config))
        origin = config["repos"]["lib"]["remotes"]["origin"]
        for args in (("sync",), ("repo", "add", origin)):
            with self.subTest(args[0]):
                shutil.rmtree(lib)
                result = self.epc(*args, cwd=ws, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("the remote upstream of lib", result.stderr)
                self.assertTrue((lib / "README.md").is_file())

    def test_epc_convert_repo_add_and_sync_name_one_step_for_a_folder_of_main(self) -> None:
        ws = self.workspace("app")
        app, extra = ws / "main" / "app", ws / "main" / "extra"
        lib = self.remote("lib")
        named = f"extra={lib}"

        def clone_there() -> None:
            run("git", "clone", "-q", lib, extra, cwd=self.dir)

        def without_origin() -> None:
            clone_there()
            git("remote", "remove", "origin", cwd=extra)

        def without_url() -> None:
            clone_there()
            git("config", "--unset", "remote.origin.url", cwd=extra)

        def clone_of_upstream() -> None:
            clone_there()
            git("remote", "set-url", "origin", UPSTREAM, cwd=extra)

        def linked() -> None:
            git("worktree", "add", "-q", "-b", "look", extra, cwd=app)

        for case, place, args, step in (
            ("no origin", without_origin, (named,), f"`git -C {extra} remote add origin <url>`"),
            (
                "an origin without a URL",
                without_url,
                (named,),
                f"`git -C {extra} remote set-url origin <url>`",
            ),
            ("a linked worktree", linked, (named,), f"`git -C {app} worktree move {extra} "),
            (
                "a clone under --fork",
                clone_of_upstream,
                ("--fork", f"extra={UPSTREAM}"),
                f"`epc repo add extra={UPSTREAM}`",
            ),
        ):
            with self.subTest(case):
                place()
                self.assertIn(step, self.epc("sync", cwd=ws).stdout)
                self.assertIn(step, self.epc("convert", cwd=extra, check=False).stderr)
                self.assertIn(step, self.refused(*args, cwd=ws))
                shutil.rmtree(extra)
                git("worktree", "prune", cwd=app)
        with self.subTest("a clone of another repo under --fork"):
            clone_there()
            refused = self.refused("--fork", f"extra={UPSTREAM}", cwd=ws)
            self.assertIn(
                f"a clone of {lib}; run `epc repo add --fork up-extra={UPSTREAM}`", refused
            )

    def test_epc_repo_add_restores_and_keeps_a_clone_only_for_the_origin_url_itself(
        self,
    ) -> None:
        ws = self.workspace("app")
        app = ws / "main" / "app"
        lib, other = self.remote("lib"), self.remote("other")
        git("config", f"url.{other}.insteadOf", str(lib), cwd=app)
        with self.subTest("a listed repo without its checkout"):
            config = self.config()
            config["repos"]["lib"] = {"remotes": {"origin": str(other)}}
            (ws / "epicycle.json").write_text(json.dumps(config))
            refused = self.refused(f"lib={lib}", cwd=app)
            self.assertFalse((ws / "main" / "lib").exists())
            (command,) = re.findall(r"`(epc repo add [^`]+)`", refused)
            self.epc(*shlex.split(command)[1:], cwd=app)
            self.assertTrue((ws / "main" / "lib" / ".git").is_dir())
        with self.subTest("a clone in place"):
            run("git", "clone", "-q", other, ws / "main" / "extra", cwd=self.dir)
            self.refused(f"extra={lib}", cwd=app)
            self.assertNotIn("extra", self.config()["repos"])

    def test_epc_repo_add_lists_no_remote_without_a_url_of_a_clone_in_place(self) -> None:
        ws = self.workspace("app")
        extra = self.unlisted(ws)
        git("config", "remote.mirror.prune", "true", cwd=extra)
        git("config", "remote.backup.pushurl", "https://example.invalid/b.git", cwd=extra)
        personal = self.dir / "gitconfig"
        personal.write_text('[remote "upstream"]\n\tprune = true\n')
        self.env["GIT_CONFIG_GLOBAL"] = str(personal)
        origin = str(self.dir / "lib.git")
        self.epc("repo", "add", f"extra={origin}", cwd=ws)
        self.assertEqual(self.config()["repos"]["extra"]["remotes"], {"origin": origin})

    def test_epc_repo_add_of_a_clone_on_a_work_branch_gives_the_steps_that_move_it(self) -> None:
        ws = self.workspace("app")
        extra = self.unlisted(ws)
        git("switch", "-q", "-c", "feat/mine", cwd=extra)
        out = self.epc("repo", "add", f"extra={self.dir / 'lib.git'}", cwd=ws).stdout
        self.assertIn(f"{extra} is on feat/mine, not main;", out)
        self.assertIn("epc feature start feat/mine --repo extra", out)

    def test_epc_repo_add_onto_a_folder_a_killed_run_left_names_the_folder_and_the_rerun(
        self,
    ) -> None:
        ws = self.workspace("app")
        remote = self.remote("lib")
        left = ws / "main" / "lib"
        left.mkdir()
        self.assertIn(str(left.resolve()), self.refused(remote, cwd=ws))

    def test_epc_repo_add_refuses_a_name_or_origin_it_cannot_list_before_any_clone(self) -> None:
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["remotes"]["origin"]
        remote = self.remote("lib")
        before = snapshot(self.outside)
        for case, given, named in (
            (
                "a name another repo holds, ignoring case",
                f"APP={remote}",
                ("app", "APP", f"`epc repo add {self.dir.name}-APP={remote}`"),
            ),
            (
                "an origin another repo holds",
                f"other={origin}",
                (f"{origin} as app",),
            ),
            (
                "a name that is no folder name",
                f"my lib={remote}",
                ("'my lib'",),
            ),
        ):
            with self.subTest(case):
                refused = self.refused(given, cwd=ws)
                for value in named:
                    self.assertIn(value, refused)
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_takes_the_ssh_and_the_https_url_of_a_repo_as_one(self) -> None:
        ws = self.workspace("app")
        url = "https://github.com/up/app.git"
        git("remote", "set-url", "origin", url, cwd=ws / "main" / "app")
        data = self.config()
        data["repos"]["app"]["remotes"]["origin"] = url
        (ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        before = snapshot(self.outside)
        ssh = "git@github.com:up/app.git"
        self.assertIn(f"{ssh} as app", self.refused(f"other={ssh}", cwd=ws))
        self.epc("repo", "add", ssh, cwd=ws)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_lists_an_https_url_without_its_user_part(self) -> None:
        ws, bare = self.workspace("app"), "https://example.invalid/lib.git"
        self.env = dict(
            self.env,
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.remote('lib')}.insteadOf",
            GIT_CONFIG_VALUE_0=bare,
        )
        result = self.epc("repo", "add", "https://alice:s3cret@example.invalid/lib.git", cwd=ws)
        self.assertIn(f"epc: cloned {bare} into {ws / 'main' / 'lib'}", result.stdout)
        self.assertIn("dropped the credentials in the URL of lib", result.stderr)
        self.assertEqual(git("config", "remote.origin.url", cwd=ws / "main" / "lib"), bare)
        said = result.stdout + result.stderr + (ws / "epicycle.json").read_text()
        self.assertNotIn("s3cret", said)
        self.assertNotIn("alice", said)

    def test_in_an_agents_session_the_setup_that_repo_add_names_is_the_users_to_run(
        self,
    ) -> None:
        ws = self.workspace("app")
        self.env = dict(self.env, EPICYCLE_AGENT="1")
        out = self.epc("repo", "add", self.remote("lib"), cwd=ws).stdout
        (line,) = [t for t in out.splitlines() if "names the setup" in t]
        self.assertIn(f"ask the user to run it in {ws / 'main' / 'lib'}", line)

    def test_epc_repo_add_of_several_repos_clones_and_lists_each(self) -> None:
        ws = self.workspace("app")
        lib, docs = self.remote("lib"), self.remote("docs", adopted=False)
        out = self.epc("repo", "add", lib, docs, cwd=ws).stdout
        for name, remote in (("lib", lib), ("docs", docs)):
            with self.subTest(f"{name} is cloned and listed"):
                self.assertIn(f"epc: cloned {remote} into {ws / 'main' / name}", out)
                self.assertEqual(self.config()["repos"][name], {"remotes": {"origin": str(remote)}})
        with self.subTest("one line names both, listed in order"):
            self.assertIn(f"epc: added lib, docs to {ws / 'epicycle.json'}", out)
            self.assertEqual(list(self.config()["repos"]), ["app", "lib", "docs"])
        for name in ("lib", "docs"):
            with self.subTest("the kit's hooks are in its git config", repo=name):
                self.assertEqual(hooks.problems(ws / "main" / name), [])

    @unittest.skipIf(os.geteuid() == 0, "root writes any folder")
    def test_epc_repo_add_and_epc_convert_name_both_a_hook_and_a_peer_they_cannot_write(
        self,
    ) -> None:
        ws = self.workspace("app")
        app = ws / "main" / "app"
        git("worktree", "add", "-q", "-b", "feat/x", ws / "feat" / "x" / "app", cwd=app)
        git("config", "--remove-section", "hook.epc-pre-commit", cwd=app)
        (app / ".git" / "config.lock").touch()
        lib, docs = self.remote("lib"), self.dir / "docs"
        run("git", "clone", "-q", self.remote("docs"), docs, cwd=self.dir)
        # No worktree can be added to the feature folder.
        folder = ws / "feat" / "x"
        self.addCleanup(folder.chmod, folder.stat().st_mode)
        folder.chmod(0o555)
        for name, cwd, command in (
            ("lib", ws, ("repo", "add", lib)),
            ("docs", self.outside, ("convert", docs, "--dir", ws)),
        ):
            with self.subTest(name):
                result = self.epc(*command, cwd=cwd, check=False)
                self.assertEqual(result.returncode, 1, result.stdout)
                (refusal,) = [t for t in result.stderr.splitlines() if t.startswith("epc ")]
                self.assertIn(f"cannot write the hooks of {app}", refusal)
                self.assertIn(str(folder / name), refusal)

    def test_epc_repo_add_refuses_a_repo_without_a_commit(self) -> None:
        ws = self.workspace("app")
        empty = self.dir / "empty.git"
        run("git", "init", "-q", "--bare", empty, cwd=self.dir)
        stderr = self.refused(empty, cwd=ws)
        self.assertIn(str(empty), stderr)
        self.assertIn("push a first one", stderr)
        self.assertEqual(list(self.config()["repos"]), ["app"])
        self.assertFalse((ws / "main" / "empty").exists())

    def test_epc_repo_add_with_one_failing_repo_lists_none_and_leaves_no_clone(self) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")
        bad = self.remote("bad", config={"check": "true", "unknown": 1})
        before = snapshot(self.outside)
        stderr = self.refused(lib, bad, cwd=ws)
        self.assertTrue(
            stderr.startswith(f"epc repo add: the repo bad from {bad} cannot join the workspace: "),
            stderr,
        )
        self.assertIn("'unknown'", stderr)
        # Only ws/main changes its mtime: the clones came and went.
        self.assertEqual(unstamped(snapshot(self.outside), "ws/main"), unstamped(before, "ws/main"))
        self.assertEqual(list(self.config()["repos"]), ["app"])

    def test_a_repo_that_needs_a_newer_epc_is_refused_with_the_upgrade(self) -> None:
        ws = self.workspace("app")
        ahead = {"minimum_version": "v0.11.0", "other": 1}
        upgrade = r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`"
        with self.subTest("epc repo add"):
            remote, before = self.remote("ahead", config=ahead), snapshot(self.outside)
            said = self.refused(remote, cwd=ws)
            self.assertRegex(said, upgrade)
            self.assertNotIn("other", said)
            # Only ws/main changes its mtime: the clone came and went.
            self.assertEqual(
                unstamped(snapshot(self.outside), "ws/main"), unstamped(before, "ws/main")
            )
        with self.subTest("in a new worktree"):
            source = self.dir / "app-source"
            (source / "epicycle.json").write_text(json.dumps(ahead))
            git("commit", "-qam", "chore: update epicycle", cwd=source)
            git("push", "-q", self.dir / "app.git", "main", cwd=source)
            added = self.epc("feature", "start", "fix/x", cwd=ws, check=False)
            self.assertEqual(added.returncode, 1, added.stdout)
            self.assertRegex(added.stderr, upgrade)
        with self.subTest("a missing primary checkout that epc sync clones"):
            shutil.rmtree(ws / "main" / "app")
            synced = self.epc("sync", cwd=ws, check=False)
            self.assertEqual(synced.returncode, 1, synced.stdout)
            self.assertRegex(synced.stderr, upgrade)

    def test_epc_repo_add_outside_a_workspace_refuses_naming_epc_clone(self) -> None:
        remote = self.remote("lib")
        self.assertIn(f"`epc clone {remote}`", self.refused(remote, cwd=self.outside))

    def test_epc_repo_add_to_an_empty_workspace_clones_the_repo_into_main(self) -> None:
        ws = self.outside / "empty"
        ws.mkdir()
        (ws / "epicycle.json").write_text(json.dumps({"repos": {}}))
        remote = self.remote("lib")
        self.epc("repo", "add", remote, cwd=ws)
        self.assertTrue((ws / "main" / "lib" / ".git").is_dir())
        self.assertEqual(
            json.loads((ws / "epicycle.json").read_text())["repos"],
            {"lib": {"remotes": {"origin": str(remote)}}},
        )

    def test_epc_repo_add_beside_a_listed_repo_whose_primary_checkout_is_absent_adds_the_repo(
        self,
    ) -> None:
        ws = self.workspace("app")
        data = self.config()
        data["repos"]["docs"] = {
            "remotes": {"origin": "https://example.invalid/docs.git"},
            "check": "true",
            "checkout": {"setup": "true"},
        }
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        self.assertTrue((ws / "main" / "lib" / ".git").is_dir())
        self.assertFalse((ws / "main" / "docs").exists())
        self.assertEqual(list(self.config()["repos"]), ["app", "docs", "lib"])

    def test_epc_repo_add_refuses_a_name_the_workspace_holds_suggesting_the_owner_prefixed_name(
        self,
    ) -> None:
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["remotes"]["origin"]
        other = self.dir / "a folder" / "other"
        shutil.copytree(self.remote("lib"), other / "app.git")
        named = f"other-app={other / 'app.git'}"
        before = snapshot(self.outside)
        refused = self.refused(other / "app.git", cwd=ws)
        for value in (
            "app",
            origin,
            other / "app.git",
            f"`{shlex.join(['epc', 'repo', 'add', named])}`",
        ):
            self.assertIn(str(value), refused)
        self.assertEqual(snapshot(self.outside), before)
        self.epc("repo", "add", named, cwd=ws)
        self.assertTrue((ws / "main" / "other-app" / ".git").is_dir())
        # A listed name with another listed repo's URL gets no command that is refused too.
        refused = self.refused(f"app={other / 'app.git'}", cwd=ws)
        self.assertIn("other-app", refused)
        self.assertNotIn("`epc repo add", refused)

    def test_the_epc_repo_add_a_refused_write_names_adds_a_repo_named_like_a_listed_one(
        self,
    ) -> None:
        ws = self.workspace("app")
        shutil.copytree(self.remote("lib"), self.dir / "github" / "source" / "app.git")
        self.env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.dir / 'github'}/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
        )
        command = str(agent.unlisted(ws, "source/app")).split("`")[1]
        self.epc(*shlex.split(command)[1:], cwd=ws)
        self.assertIn("source-app", self.config()["repos"])

    def test_epc_repo_add_waits_for_the_workspaces_holder_and_lists_its_repo_beside_the_holders(
        self,
    ) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")

        def holder() -> None:
            data = self.config()
            data["repos"]["web"] = {"remotes": {"origin": "https://example.invalid/web.git"}}
            (ws / "epicycle.json").write_text(json.dumps(data))

        added = overtaken(("repo", "add", str(lib)), self.env, ws, "workspace", str(ws), holder)
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual(list(self.config()["repos"]), ["app", "web", "lib"])
        agents = (ws / "AGENTS.md").read_text().splitlines()
        for repo in ("app", "web", "lib"):
            self.assertIn(f"@main/{repo}/AGENTS.md", agents)

    def test_epc_repo_add_of_an_origin_listed_while_it_waited_writes_nothing_and_removes_its_clone(
        self,
    ) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")
        path = ws / "epicycle.json"
        held = self.config()
        held["repos"]["other"] = {"remotes": {"origin": str(lib)}}
        refused = overtaken(
            ("repo", "add", str(lib)),
            self.env,
            ws,
            "workspace",
            str(ws),
            lambda: path.write_text(json.dumps(held)),
        )
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(str(lib), refused.stderr)
        self.assertEqual(self.config(), held)
        self.assertEqual(os.listdir(ws / "main"), ["app"])

    def test_epc_clone_and_epc_init_refuse_naming_epc_repo_add_where_another_command_made_the_workspace(
        self,
    ) -> None:
        app = os.path.relpath(self.remote("app"), self.outside)
        theirs = {"repos": {}}
        for name, *args in (("one", "init", "one"), ("two", "clone", app, "--dir", "two")):
            ws = self.outside / name
            with self.subTest(args[0]):
                refused = overtaken(
                    args,
                    self.env,
                    self.outside,
                    "workspace",
                    str(ws),
                    lambda ws=ws: (ws / "epicycle.json").write_text(json.dumps(theirs)),
                    EPC,
                )
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn("`epc repo add ", refused.stderr)
                self.assertEqual(json.loads((ws / "epicycle.json").read_text()), theirs)
        self.assertIn(str(ws / "main"), refused.stderr)
        self.assertIn(f"`epc repo add app={self.outside}/{app}` in {ws}", refused.stderr)
        self.assertTrue((ws / "main" / "app" / ".git").is_dir())


class ForkTest(RepoAddCase):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.github = self.dir / "github"
        upstream = self.github / "up" / "lib.git"
        run(
            "git",
            "clone",
            "-q",
            "--bare",
            self.remote("lib", adopted=False),
            upstream,
            cwd=self.dir,
        )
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
            self.host.env(USER_TOKEN),
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.github}/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
        )
        self.host.repo("up/lib")
        self.workspace("app")

    def held_fork(self, issues: bool = True, unserved: int = 0, name: str = "alice/lib") -> None:
        self.host.repo(name, parent="up/lib")
        self.host.answers[f"/repos/{name}"].update(
            has_issues=issues, created_at="2020-01-01T00:00:00Z"
        )
        self.host.served(name, unserved)

    def read(self, name: str) -> str:
        return f"{self.github}/{name}.git"

    def with_app(self, installed: Literal[True] | Sequence[str]) -> None:
        self.host.app(installed=installed)
        self.env.update(self.host.app_env())

    def contents(self) -> dict[str, tuple[str | bytes | None, int]]:
        """snapshot without its times and reflogs, which a fetch renews."""
        files = snapshot(self.outside).items()
        return {path: entry[:2] for path, entry in files if "/.git/logs" not in path}

    def add(self) -> str:
        return self.epc("repo", "add", "--fork", UPSTREAM, cwd=self.ws).stdout

    def fork_writes(self) -> list[tuple[str, Json]]:
        return [write for write in self.host.writes if write[0] == "/repos/up/lib/forks"]

    def test_epc_repo_add_fork_of_a_fork_the_user_holds_lists_it_as_origin_and_upstream(
        self,
    ) -> None:
        self.held_fork()
        out = self.add()
        lib = self.ws / "main" / "lib"
        with self.subTest("the fork is origin and the upstream is listed"):
            self.assertEqual(
                self.config()["repos"]["lib"],
                {"remotes": {"origin": self.read("alice/lib"), "upstream": self.read("up/lib")}},
            )
            self.assertEqual(git("config", "remote.origin.url", cwd=lib), FORK)
            self.assertEqual(git("config", "remote.upstream.url", cwd=lib), UPSTREAM)
            fetched = git("config", "--get-all", "remote.origin.fetch", cwd=lib)
            self.assertIn("refs/epicycle/sent/", fetched)
            self.assertEqual(
                git("rev-parse", "refs/remotes/upstream/main", cwd=lib),
                git("rev-parse", "HEAD", cwd=lib),
            )
        with self.subTest("origin is gh's default repo"):
            self.assertEqual(
                git("config", "--get-regexp", r"^remote\..*\.gh-resolved$", cwd=lib),
                "remote.origin.gh-resolved base",
            )
        with self.subTest("no fork is made and the host takes no write"):
            self.assertEqual(self.fork_writes(), [])
            self.assertEqual(self.host.writes, [])
            self.assertNotIn("made the fork", out)
        with self.subTest("a second add changes no file and asks the host nothing"):
            before, asked = self.contents(), len(self.host.authorizations)
            self.add()
            self.assertEqual(self.contents(), before)
            self.assertEqual(len(self.host.authorizations), asked)
        with self.subTest("epc sync names no remote of the new repo"):
            self.assertNotIn("the remote", self.epc("sync", cwd=self.ws).stdout)

    def test_epc_repo_add_fork_refuses_in_an_agent_session_and_sends_no_request(self) -> None:
        self.host.repo("alice/tool")
        run(
            "git",
            "clone",
            "-q",
            "--bare",
            self.read("up/lib"),
            self.read("alice/tool"),
            cwd=self.dir,
        )
        self.epc("repo", "add", "https://github.com/alice/tool.git", cwd=self.ws)
        self.host.authorizations.clear()
        before, env = self.contents(), self.env
        for name in ("EPICYCLE_AGENT", "CLAUDE_CODE_CHILD_SESSION"):
            with self.subTest(name):
                self.env = {**env, name: "1"}
                refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
                self.assertIn(f"ask the user to run `epc repo add --fork {UPSTREAM}`", refusal)
                self.assertEqual(self.host.authorizations, [])
                self.assertEqual(self.contents(), before)
        self.assertIn(
            f"run `epc clone --fork {UPSTREAM}`",
            self.refused("--fork", UPSTREAM, cwd=self.outside),
        )

    def test_epc_repo_add_fork_clones_no_second_time_a_fork_that_has_a_misplaced_clone(
        self,
    ) -> None:
        self.held_fork()
        # An ssh that serves the repos of self.github: git rewrites no SSH URL here.
        ssh = self.dir / "ssh"
        ssh.write_text(
            f'#!/bin/sh\nfor last; do :; done\ncd {shlex.quote(str(self.github))} && eval "$last"\n'
        )
        ssh.chmod(0o755)
        self.env.update(GIT_SSH_COMMAND=str(ssh), GIT_SSH_VARIANT="simple")
        origin, made = "git@github.com:alice/lib.git", self.ws
        # Out of place, and in main/ without a line in the config.
        for number, at in enumerate(("lib", "main/lib")):
            with self.subTest(at):
                ws = self.outside / f"fork{number}"
                shutil.copytree(made, ws, symlinks=True)
                folder = self.misplaced_in(ws, at, self.read("alice/lib"))
                git("remote", "set-url", "origin", origin, cwd=folder)
                refused = self.refused("--fork", UPSTREAM, cwd=ws)
                self.assertEqual((ws / "main" / "lib").exists(), at == "main/lib")
                self.take_steps(refused, folder, ws)
                listed = json.loads((ws / "epicycle.json").read_text())["repos"]
                self.assertEqual(
                    listed["lib"]["remotes"], {"origin": origin, "upstream": self.read("up/lib")}
                )
                self.assertNotIn(" clone ", self.epc("sync", cwd=ws).stdout)
                self.assertNotIn("does not list", self.epc("sync", cwd=ws).stdout)

    def test_epc_repo_add_fork_of_a_repo_that_needs_a_newer_epc_changes_nothing(self) -> None:
        self.host.forkable("up/lib", "alice/lib")
        upstream = self.github / "up" / "lib.git"
        ahead = self.remote("ahead", config={"minimum_version": "v0.11.0", "other": 1})
        for listed in (False, True):
            with self.subTest(listed=listed):
                if listed:
                    self.epc("repo", "add", UPSTREAM, cwd=self.ws)
                held = git("rev-parse", "main", cwd=upstream)
                git("fetch", "-q", ahead, "+main:main", cwd=upstream)
                before = self.contents()
                said = self.refused("--fork", UPSTREAM, cwd=self.ws)
                self.assertRegex(said, r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`")
                self.assertEqual(self.host.writes, [])
                self.assertEqual(self.contents(), before)
                git("update-ref", "refs/heads/main", held, cwd=upstream)

    def test_epc_clone_fork_of_a_repo_whose_config_is_refused_makes_no_fork(self) -> None:
        refused = self.remote("refused", config={"check": "true", "version": "v0.1.0"})
        shutil.copytree(refused, self.github / "up" / "refused.git")
        self.host.repo("up/refused")
        self.host.forkable("up/refused", "alice/refused")
        url = "https://github.com/up/refused.git"
        result = self.epc("clone", "--fork", url, "--dir", "new", cwd=self.outside, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stderr, "refused.*epicycle.json.*'version'")
        self.assertEqual(self.host.writes, [])
        self.assertFalse((self.outside / "new").exists())

    def test_epc_repo_add_fork_makes_the_fork_where_the_user_holds_none(self) -> None:
        self.host.forkable("up/lib", "alice/lib", unserved=2)
        out = self.add()
        with self.subTest("it makes the fork and waits until the host serves it"):
            self.assertEqual(self.fork_writes(), [("/repos/up/lib/forks", {})])
            self.assertEqual(self.host.requests.count("/repos/alice/lib/branches/main"), 3)
        with self.subTest("the fork is cloned as origin"):
            self.assertEqual(
                self.config()["repos"]["lib"]["remotes"]["origin"], self.read("alice/lib")
            )
            self.assertTrue((self.ws / "main" / "lib" / ".git").is_dir())
        with self.subTest("a line says its Actions are off"):
            (line,) = [line for line in out.splitlines() if "made the fork" in line]
            self.assertIn("alice/lib of up/lib", line)
            self.assertIn("https://github.com/alice/lib/actions", line)

    def test_epc_repo_add_fork_names_the_fork_and_the_rerun_where_the_host_serves_no_fork_within_the_time_limit(
        self,
    ) -> None:
        (self.github / "alice" / "lib.git").rename(self.github / "unserved.git")
        before = snapshot(self.ws)
        for case, fork in (
            ("made", lambda: self.host.forkable("up/lib", "alice/lib", unserved=10**6)),
            ("held", lambda: self.held_fork(unserved=10**6)),
        ):
            fork()
            with (
                self.subTest(case),
                mock.patch.dict(os.environ, self.env, clear=True),
                mock.patch.object(clone, "FORK_WAIT", 0),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(Failure) as caught:
                    clone.repo_add([UPSTREAM], cwd=self.ws, fork=True)
                said = str(caught.exception)
                self.assertIn("alice/lib of up/lib", said)
                self.assertIn(f"run `epc repo add --fork {UPSTREAM}` again", said)
                self.assertEqual(snapshot(self.ws), before)

    def test_epc_repo_add_fork_turns_the_forks_issues_on_and_says_so(self) -> None:
        self.held_fork(issues=False)
        out = self.add()
        with self.subTest("the issues are turned on"):
            self.assertEqual(self.host.writes, [("/repos/alice/lib", {"has_issues": True})])
            self.assertIs(self.host.answers["/repos/alice/lib"]["has_issues"], True)
        with self.subTest("one line says so"):
            notes = [line for line in out.splitlines() if "issues" in line]
            self.assertEqual(notes, ["epc: turned on the issues of the fork alice/lib"])

    def test_epc_repo_add_fork_names_the_step_whose_host_write_failed(self) -> None:
        self.held_fork(issues=False)
        self.host.refuse("/repos/alice/lib", 403)
        before = snapshot(self.ws)
        self.assertRegex(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            rf"\Aepc repo add: turning on the issues of the fork alice/lib failed on GitHub: 403 .*: refused; "
            rf"run `epc repo add --fork {re.escape(UPSTREAM)}` again\n\Z",
        )
        self.assertEqual(snapshot(self.ws), before)
        self.host.refuse("/repos/alice/lib", None)
        self.host.refuse("/repos/up/lib/forks", 403)
        self.host.answers.pop("/repos/alice/lib")
        self.assertRegex(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            rf"\Aepc repo add: making the fork of up/lib failed on GitHub: 403 .*: refused; "
            rf"run `epc repo add --fork {re.escape(UPSTREAM)}` again\n\Z",
        )

    def test_epc_repo_add_fork_names_the_step_whose_host_read_failed(self) -> None:
        self.held_fork()
        self.host.deny("/repos/alice/lib")
        self.assertRegex(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            rf"\Aepc repo add: finding the user's fork of up/lib failed on GitHub: 403 .*: denied; "
            rf"run `epc repo add --fork {re.escape(UPSTREAM)}` again\n\Z",
        )
        self.host.deny("/repos/alice/lib", None)
        self.host.deny("/repos/alice/lib/branches/main")
        self.assertRegex(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            rf"\Aepc repo add: reading the default branch of the fork alice/lib failed on GitHub: 403 .*: denied; "
            rf"run `epc repo add --fork {re.escape(UPSTREAM)}` again\n\Z",
        )
        self.assertNotIn("lib", self.config()["repos"])
        self.host.deny("/repos/alice/lib/branches/main", 401, "Bad credentials")
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        self.assertEqual(refusal.count("gh auth login"), 1, refusal)

    def test_epc_repo_add_fork_reads_a_fork_it_makes_whose_answer_names_no_parent(self) -> None:
        self.host.forkable("up/lib", "alice/lib", parentless=True)
        self.add()
        paths = [path for _, path, _ in self.host.authorizations]
        self.assertIn("/repos/alice/lib", paths[paths.index("/repos/up/lib/forks") :])
        self.assertEqual(self.config()["repos"]["lib"]["remotes"]["origin"], self.read("alice/lib"))

    def test_epc_repo_add_fork_refuses_a_fork_whose_parent_is_another_repo_naming_the_fork_and_its_parent(
        self,
    ) -> None:
        self.host.repo("up/other")
        self.host.repo("alice/lib", parent="up/other")
        self.host.served("alice/lib")
        self.host.forkable("up/lib", "alice/lib", held=True)
        before = snapshot(self.ws)
        refused = self.refused("--fork", UPSTREAM, cwd=self.ws)
        for value in ("alice/lib", "up/other", f"`epc repo add --fork {UPSTREAM}`"):
            self.assertIn(value, refused)
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(self.host.writes, [("/repos/up/lib/forks", {})])

    def list_as(self, name: str, url: str) -> None:
        """Lists the repo of url as name, its config naming url as origin."""
        self.epc("repo", "add", f"{name}={url}", cwd=self.ws)
        data = self.config()
        data["repos"][name]["remotes"]["origin"] = url
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")

    def remotes(self, name: str) -> tuple[str, str]:
        primary = self.ws / "main" / name
        return (
            git("config", "remote.origin.url", cwd=primary),
            git("config", "remote.upstream.url", cwd=primary),
        )

    def test_epc_repo_add_fork_of_a_listed_upstream_makes_the_users_fork_its_origin(self) -> None:
        for name in ("lib", "mine"):
            with self.subTest(name):
                self.setUp()
                self.host.forkable("up/lib", "alice/lib")
                self.epc("repo", "add", f"{name}={UPSTREAM}", cwd=self.ws)
                out = self.add()
                self.assertEqual(self.fork_writes(), [("/repos/up/lib/forks", {})])
                self.assertEqual(self.remotes(name), (FORK, UPSTREAM))
                self.assertEqual(
                    self.config()["repos"][name]["remotes"],
                    {"origin": self.read("alice/lib"), "upstream": self.read("up/lib")},
                )
                self.assertEqual(list(self.config()["repos"]), ["app", name])
                self.assertIn(f"origin of {name} is now {FORK}", out)
                before = self.contents()
                self.add()
                self.assertEqual(self.contents(), before)
                self.assertEqual(len(self.fork_writes()), 1)

    def test_epc_repo_add_fork_adds_the_upstream_to_a_fork_listed_under_another_name(self) -> None:
        self.held_fork()
        self.list_as("mine", FORK)
        self.add()
        self.assertEqual(self.remotes("mine"), (FORK, UPSTREAM))
        self.assertEqual(self.config()["repos"]["mine"]["remotes"]["upstream"], self.read("up/lib"))
        self.assertEqual(list(self.config()["repos"]), ["app", "mine"])
        self.assertEqual(self.host.writes, [])
        before = self.contents()
        self.add()
        self.assertEqual(self.contents(), before)

    def test_epc_repo_add_fork_of_a_listed_repo_whose_change_is_refused_leaves_its_checkout_as_it_was(
        self,
    ) -> None:
        self.held_fork()
        self.epc("repo", "add", UPSTREAM, cwd=self.ws)
        primary, path = self.ws / "main" / "lib", self.ws / "epicycle.json"
        before = git("config", "--local", "--list", cwd=primary)
        held = self.config()
        held["repos"]["other"] = {"remotes": {"origin": self.read("alice/lib")}}
        blocked = self.dir / "cache-file"
        blocked.write_text("")
        with self.subTest("an origin listed meanwhile"):
            refused = overtaken(
                ("repo", "add", "--fork", UPSTREAM),
                self.env,
                self.ws,
                "workspace",
                str(self.ws),
                lambda: path.write_text(json.dumps(held)),
            )
            self.assertEqual(refused.returncode, 1, refused.stdout)
            self.assertEqual(self.config(), held)
            self.assertEqual(git("config", "--local", "--list", cwd=primary), before)
        del held["repos"]["other"]
        path.write_text(json.dumps(held))
        with self.subTest("a cache that takes no lock"):
            self.env["EPICYCLE_CACHE"] = str(blocked)
            self.refused("--fork", UPSTREAM, cwd=self.ws)
            self.assertEqual(self.config(), held)
            self.assertEqual(git("config", "--local", "--list", cwd=primary), before)
        self.env["EPICYCLE_CACHE"] = str(self.dir / "cache")
        path.chmod(0o444)
        if os.access(path, os.W_OK):  # root writes any file
            return
        with self.subTest("a read-only config"):
            self.refused("--fork", UPSTREAM, cwd=self.ws)
            self.assertEqual(git("config", "--local", "--list", cwd=primary), before)

    def test_epc_repo_add_fork_of_an_upstream_and_its_fork_listed_as_two_repos_names_removing_one(
        self,
    ) -> None:
        self.host.repo("up/other")
        for case, upstream in (
            ("the fork alone", None),
            ("the fork listing the upstream", "up/lib"),
            ("the fork listing another upstream", "up/other"),
        ):
            with self.subTest(case):
                self.setUp()
                self.held_fork()
                self.list_as("mine", FORK)
                if upstream:
                    data = self.config()
                    data["repos"]["mine"]["remotes"]["upstream"] = f"https://github.com/{upstream}"
                    (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
                self.epc("repo", "add", UPSTREAM, cwd=self.ws)
                before = snapshot(self.outside)
                refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
                self.assertIn(f"mv {self.ws.resolve() / 'main' / 'mine'} <new folder>", refusal)
                self.assertIn("delete repos.mine from", refusal)
                self.assertIn(f"`epc repo add --fork {UPSTREAM}` again", refusal)
                self.assertEqual(snapshot(self.outside), before)
                self.assertEqual(self.host.writes, [])

    def test_the_printed_steps_for_a_fork_listed_as_its_own_repo_leave_one_repo_with_its_branches(
        self,
    ) -> None:
        self.held_fork()
        self.list_as("mine", FORK)
        tree = self.ws / "feat" / "open" / "mine"
        mine = self.ws / "main" / "mine"
        git("worktree", "add", "-q", "-b", "feat/open", tree, cwd=mine)
        git("commit", "-q", "--allow-empty", "-m", "feat: open", cwd=tree)
        opened = git("rev-parse", "HEAD", cwd=tree)
        self.epc("repo", "add", UPSTREAM, cwd=self.ws)
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        aside = self.dir / "aside"
        for value, filled in (
            ("<new folder>", str(aside)),
            ("<path of each worktree>", str(tree)),
            ("<branch>", "feat/open"),
            ("<type>/<slug>", "feat/brought"),
        ):
            refusal = refusal.replace(value, filled)
        move, repair, rerun, fetch = re.findall(r"`([^`]+)`", refusal)
        run(*shlex.split(move), cwd=self.ws)
        run(*shlex.split(repair), cwd=self.ws)
        self.assertEqual(git("rev-parse", "HEAD", cwd=tree), opened)
        data = self.config()
        del data["repos"]["mine"]
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        self.epc(*shlex.split(rerun)[1:], cwd=self.ws)
        run(*shlex.split(fetch), cwd=self.ws, env=self.env)
        lib = self.ws / "main" / "lib"
        self.assertEqual(self.remotes("lib"), (FORK, UPSTREAM))
        self.assertEqual(git("rev-parse", "feat/brought", cwd=lib), opened)

    def test_epc_repo_add_fork_drops_the_push_url_the_listed_origin_had(self) -> None:
        self.held_fork()
        self.epc("repo", "add", UPSTREAM, cwd=self.ws)
        lib = self.ws / "main" / "lib"
        git("config", "remote.origin.pushurl", UPSTREAM, cwd=lib)
        self.add()
        self.assertEqual(git("remote", "get-url", "--push", "origin", cwd=lib), FORK)

    def test_epc_repo_add_fork_of_an_upstream_git_cannot_read_is_refused_and_changes_nothing(
        self,
    ) -> None:
        self.held_fork()
        self.list_as("mine", FORK)
        (self.github / "up" / "lib.git").rename(self.github / "unreadable.git")
        before = self.contents()
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        self.assertIn(f"git ls-remote {UPSTREAM}", refusal)
        self.assertEqual(self.contents(), before)

    def test_epc_repo_add_fork_of_an_upstream_a_repo_lists_already_names_the_repo_and_fetches_it(
        self,
    ) -> None:
        self.held_fork()
        self.epc("repo", "add", UPSTREAM, cwd=self.ws)
        lock = self.ws / "main" / "lib" / ".git" / "refs" / "remotes" / "upstream" / "main.lock"
        lock.parent.mkdir(parents=True)
        lock.touch()
        self.refused("--fork", UPSTREAM, cwd=self.ws)
        lock.unlink()
        out = self.epc("repo", "add", "--fork", f"other={UPSTREAM}", cwd=self.ws).stdout
        self.assertIn(f"lib lists {UPSTREAM} as upstream", out)
        self.assertEqual(list(self.config()["repos"]), ["app", "lib"])
        lib = self.ws / "main" / "lib"
        for ref in ("upstream/main", "upstream/HEAD", "origin/HEAD"):
            git("rev-parse", "--verify", f"refs/remotes/{ref}", cwd=lib)

    def test_epc_repo_add_fork_of_a_listed_upstream_without_its_checkout_changes_nothing(
        self,
    ) -> None:
        self.held_fork()
        self.add()
        shutil.rmtree(self.ws / "main" / "lib")
        before, writes = snapshot(self.outside), len(self.host.writes)
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        self.assertIn("run `epc sync`", refusal)
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(len(self.host.writes), writes)

    def test_epc_repo_add_fork_passes_over_a_listed_repo_the_host_refuses_to_show(self) -> None:
        for status in (403, 404):
            with self.subTest(status):
                self.setUp()
                self.held_fork()
                data = self.config()
                data["repos"]["secret"] = {"remotes": {"origin": "https://github.com/corp/secret"}}
                (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
                self.host.deny("/repos/corp/secret", status)
                (self.ws / "main" / "secret").mkdir()
                run("git", "init", "-q", cwd=self.ws / "main" / "secret")
                out = self.add()
                self.assertIn("left secret out", out)
                self.assertIn("lib", self.config()["repos"])

    def test_epc_repo_add_fork_refuses_a_listed_upstream_whose_checkout_is_missing_or_changed(
        self,
    ) -> None:
        self.held_fork()
        self.epc("repo", "add", UPSTREAM, cwd=self.ws)
        lib = self.ws / "main" / "lib"
        git("remote", "add", "upstream", "https://github.com/up/other.git", cwd=lib)
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        self.assertIn("remote remove upstream", refusal)
        git("remote", "remove", "upstream", cwd=lib)
        git("remote", "set-url", "origin", "https://github.com/corp/lib.git", cwd=lib)
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        self.assertIn("remote set-url origin", refusal)
        self.assertIn(f"to keep {self.read('corp/lib')}, set `repos.lib.remotes.origin`", refusal)
        shutil.rmtree(lib)
        before = snapshot(self.outside)
        refusal = self.refused("--fork", UPSTREAM, cwd=self.ws)
        self.assertIn("run `epc sync`", refusal)
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(self.host.writes, [])

    def test_epc_repo_add_fork_of_an_upstream_whose_name_a_repo_from_another_origin_holds_names_the_new_name(
        self,
    ) -> None:
        self.held_fork()
        other = self.dir / "lib.git"
        self.epc("repo", "add", other, cwd=self.ws)
        refused = self.refused("--fork", UPSTREAM, cwd=self.ws)
        for value in (other, UPSTREAM, f"`epc repo add --fork up-lib={UPSTREAM}`"):
            self.assertIn(str(value), refused)
        self.epc("repo", "add", "--fork", f"up-lib={UPSTREAM}", cwd=self.ws)
        self.assertEqual(
            self.config()["repos"]["up-lib"],
            {"remotes": {"origin": self.read("alice/lib"), "upstream": self.read("up/lib")}},
        )

    def test_epc_repo_add_fork_of_an_upstream_listed_in_another_form_or_name_changes_nothing(
        self,
    ) -> None:
        self.held_fork()
        self.add()
        data = self.config()
        data["repos"]["lib"]["remotes"]["upstream"] = "git@github.com:Up/lib"
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        self.add()
        before, asked = self.contents(), len(self.host.authorizations)
        for given in (f"up-lib={UPSTREAM}", "https://github.com/UP/LIB/"):
            with self.subTest(given):
                self.epc("repo", "add", "--fork", given, cwd=self.ws)
                self.assertEqual(self.contents(), before)
                self.assertEqual(len(self.host.authorizations), asked)

    def test_epc_repo_add_fork_makes_the_fork_and_turns_its_issues_on_with_the_users_token_where_the_agents_have_an_app(
        self,
    ) -> None:
        self.with_app(installed=True)
        self.host.forkable("up/lib", "alice/lib")
        self.add()
        writes = [entry for entry in self.host.authorizations if entry[0] != "GET"]
        self.assertEqual(
            writes,
            [
                ("POST", "/repos/up/lib/forks", f"Bearer {USER_TOKEN}"),
                ("PATCH", "/repos/alice/lib", f"Bearer {USER_TOKEN}"),
            ],
        )
        self.assertIs(self.host.answers["/repos/alice/lib"]["has_issues"], True)

    def test_epc_repo_add_fork_of_a_fork_it_makes_checks_the_apps_installation_on_it(self) -> None:
        self.with_app(installed=["up/lib"])
        self.host.forkable("up/lib", "alice/lib", unserved=2)
        out = self.add()
        with self.subTest("it prints the install page"):
            self.assertIn(
                "epc: the agents' app agents is not installed on alice/lib; install the app at "
                "https://github.com/apps/agents/installations/new",
                out.splitlines(),
            )
        with self.subTest("it reads the installation once the host serves the fork"):
            paths = [path for _, path, _ in self.host.authorizations]
            served = len(paths) - paths[::-1].index("/repos/alice/lib/branches/main")
            self.assertIn("/repos/alice/lib/installation", paths[served:])
            self.assertNotIn("/repos/alice/lib/installation", paths[:served])

    def test_a_rerun_of_epc_repo_add_fork_after_the_time_limit_prints_the_apps_install_page(
        self,
    ) -> None:
        self.with_app(installed=["up/lib"])
        self.host.forkable("up/lib", "alice/lib", unserved=10**6)
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(clone, "FORK_WAIT", 0),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(Failure),
        ):
            clone.repo_add([UPSTREAM], cwd=self.ws, fork=True)
        self.host.served("alice/lib")
        out = self.add()
        self.assertNotIn("made the fork", out)
        self.assertIn(
            "epc: the agents' app agents is not installed on alice/lib; install the app at "
            "https://github.com/apps/agents/installations/new",
            out.splitlines(),
        )

    def test_epc_repo_add_fork_waits_until_the_host_serves_a_fork_the_user_holds(self) -> None:
        self.held_fork(unserved=2)
        self.add()
        self.assertEqual(self.host.requests.count("/repos/alice/lib/branches/main"), 3)

    def test_epc_repo_add_fork_takes_the_fork_the_host_answers_under_another_name_noting_no_fork_made(
        self,
    ) -> None:
        self.host.repo("alice/lib")
        self.held_fork(name="alice/lib-1")
        self.host.forkable("up/lib", "alice/lib-1", held=True)
        run(
            "git",
            "clone",
            "-q",
            "--bare",
            self.read("up/lib"),
            self.read("alice/lib-1"),
            cwd=self.dir,
        )
        out = self.add()
        self.assertNotIn("made the fork", out)
        self.assertEqual(
            self.config()["repos"]["lib"]["remotes"]["origin"], self.read("alice/lib-1")
        )
