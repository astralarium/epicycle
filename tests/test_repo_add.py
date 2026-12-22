"""epc repo add: a repo joining a workspace."""

from __future__ import annotations

import contextlib
import io
import json
import os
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
from test_clone import SETUP
from test_clone import release_kit
from test_clone import snapshot
from test_convert import unrefreshed
from test_convert import unstamped
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402
from epicycle import workspace  # noqa: E402

UPSTREAM = "https://github.com/up/lib.git"
FORK = "https://github.com/alice/lib.git"
# The user's token; the stub's token user is alice.
USER_TOKEN = "usertoken"


# git options running none of the shims.
HOOKLESS = ("-c", "core.hooksPath=/dev/null")


# setUpModule's folder, and the remote, archives and release commits serving the fixture kit.
TMP: Path
KIT_REMOTE: Path
ARCHIVES: Path
COMMITS: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-repo-add-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


class RepoAddCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(
            ENV,
            EPICYCLE_CACHE=str(self.dir / "cache"),
            EPICYCLE_REMOTE=str(KIT_REMOTE),
            EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz",
            KIT_TEST_LOG=str(self.log),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        self.ws = self.outside / "ws"

    def remote(
        self, name: str, pinned: bool = True, config: Mapping[str, object] | None = None
    ) -> Path:
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if pinned or config is not None:
            (source / "epicycle.json").write_text(
                json.dumps(
                    config
                    if config is not None
                    else {
                        "version": "v0.9.0",
                        "commit": COMMITS["v0.9.0"],
                        "check": "true",
                        "checkout": {"setup": SETUP},
                    }
                )
            )
        (source / "README.md").write_text(f"# {name}\n")
        (source / ".gitignore").write_text("*.log\n")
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


class RepoAddTest(RepoAddCase):
    def test_epc_repo_add_to_a_one_repo_workspace_moves_no_checkout(self) -> None:
        ws = self.workspace("app")
        feature = ws / "feat-x" / "app"
        git(*HOOKLESS, "worktree", "add", "-q", "-b", "feat/x", feature, cwd=ws / "main" / "app")
        (feature / "untracked.txt").write_text("feature\n")
        before = {path: snapshot(ws / path) for path in ("main/app", "feat-x/app")}
        out = self.epc("repo", "add", self.remote("lib"), cwd=feature).stdout
        self.assertNotIn("epc: moved", out)
        for path, tree in before.items():
            with self.subTest(path=path):
                self.assertEqual(snapshot(ws / path), tree)
        self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "lib"])
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")

    def test_epc_repo_add_clones_the_new_repo_beside_the_first_and_lists_it_in_the_workspace_config(
        self,
    ) -> None:
        ws = self.workspace("app")
        app_remote = self.config()["repos"]["app"]["remotes"]["origin"]
        lib_remote = self.remote("lib")
        self.epc("repo", "add", lib_remote, cwd=ws)
        lib = ws / "main" / "lib"
        self.assertTrue((lib / ".git").is_dir())
        self.assertEqual((lib / "README.md").read_text(), "# lib\n")
        self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "lib"])
        self.assertEqual(
            self.config(),
            {
                "repos": {
                    "app": {"remotes": {"origin": app_remote}},
                    "lib": {"remotes": {"origin": str(lib_remote)}},
                },
                "version": "v0.9.0",
                "commit": COMMITS["v0.9.0"],
            },
        )
        self.assertEqual(
            self.log.read_text().splitlines()[-2:], [f"setup {ws / 'main' / 'app'}", f"setup {lib}"]
        )
        self.assertEqual(self.epc("doctor", cwd=lib).returncode, 0)

    def test_epc_repo_add_sets_remote_origin_gh_resolved_in_a_checkout_with_a_second_remote(
        self,
    ) -> None:
        ws = self.workspace("app")
        setup = f"{SETUP} && git remote add upstream https://example.invalid/upstream.git"
        self.epc(
            "repo",
            "add",
            self.remote(
                "lib",
                config={
                    "version": "v0.9.0",
                    "commit": COMMITS["v0.9.0"],
                    "check": "true",
                    "checkout": {"setup": setup},
                },
            ),
            cwd=ws,
        )
        self.assertEqual(
            git("config", "--get-regexp", r"^remote\..*\.gh-resolved$", cwd=ws / "main" / "lib"),
            "remote.origin.gh-resolved base",
        )

    def test_epc_repo_add_writes_the_shims_in_a_new_repo_holding_epicycle_json(self) -> None:
        ws = self.workspace("app", "lib")
        self.epc("repo", "add", self.remote("plain", pinned=False), cwd=ws)
        for name, shims in (("lib", True), ("plain", False)):
            checkout = ws / "main" / name
            hooks_dir = checkout / ".git" / "hooks"
            for hook in hooks.NAMES:
                with self.subTest(repo=name, hook=hook):
                    if shims:
                        self.assertEqual((hooks_dir / hook).read_text(), hooks.shim(hook))
                        self.assertTrue(os.access(hooks_dir / hook, os.X_OK))
                    else:
                        self.assertFalse((hooks_dir / hook).exists())

    def test_epc_repo_add_of_a_url_git_cannot_clone_leaves_the_workspace_as_it_was(self) -> None:
        ws = self.workspace("app")
        before = snapshot(self.outside)
        self.assertIn("git clone", self.refused(self.dir / "absent.git", cwd=ws))
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_repo_whose_epicycle_json_the_kit_refuses_naming_it(
        self,
    ) -> None:
        ws = self.workspace("app")
        remote = self.remote("lib", config={"check": "true", "extra": 1})
        # the clone, made and removed, touches the folder's mtime
        before = unrefreshed(snapshot(self.outside), "ws/main")
        stderr = self.refused(remote, cwd=ws)
        self.assertTrue(
            stderr.startswith(
                f"epc repo add: the repo lib from {remote} cannot join the workspace: "
            ),
            stderr,
        )
        self.assertIn("'extra'", stderr)
        self.assertEqual(unrefreshed(snapshot(self.outside), "ws/main"), before)
        self.assertNotIn("lib", self.config()["repos"])

    def test_epc_repo_add_refuses_a_name_another_repo_holds_ignoring_case(self) -> None:
        ws = self.workspace("app")
        remote = self.remote("lib")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(f"APP={remote}", cwd=ws),
            f"epc repo add: the workspace holds app, one name with APP ignoring case; run "
            f"`epc repo add {self.dir.name}-APP={remote}`\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_an_origin_another_repo_holds(self) -> None:
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["remotes"]["origin"]
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(f"other={origin}", cwd=ws),
            f"epc repo add: the workspace holds {origin} as app\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_name_holding_a_character_outside_letters_digits_dot_underscore_and_hyphen(
        self,
    ) -> None:
        ws = self.workspace("app")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(f"my lib={self.remote('lib')}", cwd=ws),
            "epc repo add: 'my lib' names no repo folder: letters, digits, ., _ and -, opening with "
            "neither . nor -\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_clones_several_repos_and_lists_each_in_the_workspace_config(self) -> None:
        ws = self.workspace("app")
        lib, docs = self.remote("lib"), self.remote("docs", pinned=False)
        self.log.unlink()
        out = self.epc("repo", "add", lib, docs, cwd=ws).stdout
        for name, remote in (("lib", lib), ("docs", docs)):
            with self.subTest(repo=name):
                self.assertIn(f"epc: cloned {remote} into {ws / 'main' / name}", out)
                self.assertEqual(self.config()["repos"][name], {"remotes": {"origin": str(remote)}})
        self.assertIn(f"epc: added lib, docs to {ws / 'epicycle.json'}", out)
        self.assertIn(f"setup {ws / 'main' / 'lib'}", self.log.read_text().splitlines())
        self.assertEqual(list(self.config()["repos"]), ["app", "lib", "docs"])

    def test_epc_repo_add_takes_the_name_before_an_equals_sign(self) -> None:
        ws = self.workspace("app")
        lib = self.remote("lib")
        self.epc("repo", "add", f"tools={lib}", cwd=ws)
        self.assertEqual((ws / "main" / "tools" / "README.md").read_text(), "# lib\n")
        self.assertEqual(self.config()["repos"]["tools"], {"remotes": {"origin": str(lib)}})
        self.assertNotIn("lib", self.config()["repos"])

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
        # ws/main alone changes its mtime: the clones came and went.
        self.assertEqual(unstamped(snapshot(self.outside), "ws/main"), unstamped(before, "ws/main"))
        self.assertEqual(list(self.config()["repos"]), ["app"])

    def test_epc_repo_add_outside_a_workspace_refuses_naming_epc_clone(self) -> None:
        remote = self.remote("lib")
        self.assertEqual(
            self.refused(remote, cwd=self.outside),
            f"epc repo add: runs inside a workspace; run `epc clone {remote}`\n",
        )

    def test_epc_repo_add_to_an_empty_workspace_clones_the_repo_into_main(self) -> None:
        ws = self.outside / "empty"
        ws.mkdir()
        (ws / "epicycle.json").write_text(
            json.dumps({"repos": {}, "version": "v0.9.0", "commit": COMMITS["v0.9.0"]})
        )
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

    def test_a_second_repo_add_changes_no_file(self) -> None:
        ws = self.workspace("app")
        remote = self.remote("lib")
        self.epc("repo", "add", remote, cwd=ws)
        before = snapshot(self.outside)
        self.epc("repo", "add", remote, cwd=ws / "main" / "lib")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_name_the_workspace_holds_suggesting_the_owner_prefixed_name(
        self,
    ) -> None:
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["remotes"]["origin"]
        other = self.dir / "other"
        shutil.copytree(self.remote("lib"), other / "app.git")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(other / "app.git", cwd=ws),
            f"epc repo add: the workspace holds app from {origin}, and {other / 'app.git'} is another "
            f"origin; run `epc repo add other-app={other / 'app.git'}`\n",
        )
        self.assertEqual(snapshot(self.outside), before)
        self.epc("repo", "add", f"other-app={other / 'app.git'}", cwd=ws)
        self.assertTrue((ws / "main" / "other-app" / ".git").is_dir())


class ForkTest(RepoAddCase):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.github = self.dir / "github"
        upstream = self.github / "up" / "lib.git"
        run(
            "git", "clone", "-q", "--bare", self.remote("lib", pinned=False), upstream, cwd=self.dir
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

    def add(self) -> str:
        return self.epc("repo", "add", "--fork", UPSTREAM, cwd=self.ws).stdout

    def fork_writes(self) -> list[tuple[str, Json]]:
        return [write for write in self.host.writes if write[0] == "/repos/up/lib/forks"]

    def test_epc_repo_add_fork_clones_the_users_fork_as_origin_and_lists_upstream(self) -> None:
        self.held_fork()
        self.add()
        lib = self.ws / "main" / "lib"
        self.assertEqual(
            self.config()["repos"]["lib"],
            {"remotes": {"origin": self.read("alice/lib"), "upstream": self.read("up/lib")}},
        )
        self.assertEqual(git("config", "remote.origin.url", cwd=lib), FORK)
        self.assertEqual(git("config", "remote.upstream.url", cwd=lib), UPSTREAM)
        self.assertEqual(
            git("rev-parse", "refs/remotes/upstream/main", cwd=lib),
            git("rev-parse", "HEAD", cwd=lib),
        )
        self.assertEqual(
            git("config", "--get-regexp", r"^remote\..*\.gh-resolved$", cwd=lib),
            "remote.origin.gh-resolved base",
        )

    def test_epc_repo_add_fork_makes_the_fork_where_the_user_holds_none_and_waits_until_the_host_serves_it(
        self,
    ) -> None:
        self.host.forkable("up/lib", "alice/lib", unserved=2)
        self.add()
        self.assertEqual(self.fork_writes(), [("/repos/up/lib/forks", {})])
        self.assertEqual(self.host.requests.count("/repos/alice/lib/branches/main"), 3)
        self.assertEqual(self.config()["repos"]["lib"]["remotes"]["origin"], self.read("alice/lib"))
        self.assertTrue((self.ws / "main" / "lib" / ".git").is_dir())

    def test_epc_repo_add_fork_names_the_fork_and_the_rerun_where_the_host_serves_no_fork_within_the_time_limit(
        self,
    ) -> None:
        self.host.forkable("up/lib", "alice/lib", unserved=10**6)
        before = snapshot(self.ws)
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(workspace, "FORK_WAIT", 0),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(workspace.Failure) as caught,
        ):
            workspace.repo_add([UPSTREAM], cwd=self.ws, fork=True)
        self.assertEqual(
            str(caught.exception),
            f"GitHub serves no fork alice/lib of up/lib after 0 s; run `epc repo add --fork {UPSTREAM}` "
            "again once the host serves the fork",
        )
        self.assertEqual(snapshot(self.ws), before)

    def test_epc_repo_add_fork_uses_the_users_existing_fork_and_makes_none(self) -> None:
        self.held_fork()
        out = self.add()
        self.assertEqual(self.fork_writes(), [])
        self.assertEqual(self.host.writes, [])
        self.assertNotIn("made the fork", out)

    def test_epc_repo_add_fork_turns_the_forks_issues_on(self) -> None:
        self.held_fork(issues=False)
        self.add()
        self.assertEqual(self.host.writes, [("/repos/alice/lib", {"has_issues": True})])
        self.assertIs(self.host.answers["/repos/alice/lib"]["has_issues"], True)

    def test_epc_repo_add_fork_prints_a_line_where_it_turned_the_forks_issues_on(self) -> None:
        self.held_fork(issues=False)
        notes = [line for line in self.add().splitlines() if "issues" in line]
        self.assertEqual(notes, ["epc: turned on the issues of the fork alice/lib"])

    def test_epc_repo_add_fork_names_the_step_whose_host_write_failed(self) -> None:
        self.held_fork(issues=False)
        self.host.refuse("/repos/alice/lib", 403)
        before = snapshot(self.ws)
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: turning on the issues of the fork alice/lib failed on GitHub: 403 refused; "
            f"run `epc repo add --fork {UPSTREAM}` again\n",
        )
        self.assertEqual(snapshot(self.ws), before)
        self.host.refuse("/repos/alice/lib", None)
        self.host.refuse("/repos/up/lib/forks", 403)
        self.host.answers.pop("/repos/alice/lib")
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: making the fork of up/lib failed on GitHub: 403 refused; "
            f"run `epc repo add --fork {UPSTREAM}` again\n",
        )

    def test_epc_repo_add_fork_names_the_step_whose_host_read_failed(self) -> None:
        self.held_fork()
        self.host.deny("/repos/alice/lib")
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: finding the user's fork of up/lib failed on GitHub: 403 denied; "
            f"run `epc repo add --fork {UPSTREAM}` again\n",
        )
        self.host.deny("/repos/alice/lib", None)
        self.host.deny("/repos/alice/lib/branches/main")
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: reading the default branch of the fork alice/lib failed on GitHub: 403 denied; "
            f"run `epc repo add --fork {UPSTREAM}` again\n",
        )
        self.assertNotIn("lib", self.config()["repos"])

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
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the host answers alice/lib, a fork of up/other, as the user's fork of up/lib; "
            f"add up/other with --fork, or run `epc repo add --fork {UPSTREAM}` again once alice/lib is gone\n",
        )
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(self.host.writes, [("/repos/up/lib/forks", {})])

    def test_epc_repo_add_fork_of_the_upstream_of_a_listed_fork_with_no_upstream_names_setting_its_remotes_upstream(
        self,
    ) -> None:
        self.held_fork()
        self.epc("repo", "add", FORK, cwd=self.ws)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the workspace holds lib from {self.read('alice/lib')} listing no upstream; "
            f"where it is the fork of {UPSTREAM}, set repos.lib.remotes.upstream to {UPSTREAM} in "
            f"{self.ws.resolve() / 'epicycle.json'}, then run `epc sync`; else run "
            f"`epc repo add --fork up-lib={UPSTREAM}`\n",
        )
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(self.host.writes, [])
        data = self.config()
        data["repos"]["lib"]["remotes"]["upstream"] = UPSTREAM
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        self.epc("sync", cwd=self.ws)
        self.assertEqual(
            git("config", "remote.upstream.url", cwd=self.ws / "main" / "lib"), UPSTREAM
        )
        self.add()

    def test_epc_repo_add_fork_of_the_upstream_of_a_fork_listed_under_another_name_names_setting_its_remotes_upstream(
        self,
    ) -> None:
        self.held_fork()
        self.epc("repo", "add", f"mine={FORK}", cwd=self.ws)
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the workspace holds mine from {self.read('alice/lib')} listing no upstream; "
            f"where it is the fork of {UPSTREAM}, set repos.mine.remotes.upstream to {UPSTREAM} in "
            f"{self.ws.resolve() / 'epicycle.json'}, then run `epc sync`\n",
        )
        self.assertNotIn("lib", self.config()["repos"])
        self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_repo_add_fork_of_the_upstream_of_a_fork_listed_under_another_url_form_names_setting_its_upstream(
        self,
    ) -> None:
        self.held_fork()
        data = self.config()
        data["repos"]["mine"] = {"remotes": {"origin": "git@github.com:Alice/lib"}}
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the workspace holds mine from git@github.com:Alice/lib listing no upstream; "
            f"where it is the fork of {UPSTREAM}, set repos.mine.remotes.upstream to {UPSTREAM} in "
            f"{self.ws.resolve() / 'epicycle.json'}, then run `epc sync`\n",
        )
        self.assertFalse((self.ws / "main" / "lib").exists())

    def test_epc_repo_add_fork_of_an_upstream_whose_name_a_repo_from_another_origin_holds_names_the_new_name(
        self,
    ) -> None:
        self.held_fork()
        other = self.dir / "lib.git"
        self.epc("repo", "add", other, cwd=self.ws)
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the workspace holds lib from {other} listing no upstream; where it is the "
            f"fork of {UPSTREAM}, set repos.lib.remotes.upstream to {UPSTREAM} in "
            f"{self.ws.resolve() / 'epicycle.json'}, then run `epc sync`; else run "
            f"`epc repo add --fork up-lib={UPSTREAM}`\n",
        )
        self.epc("repo", "add", "--fork", f"up-lib={UPSTREAM}", cwd=self.ws)
        self.assertEqual(
            self.config()["repos"]["up-lib"],
            {"remotes": {"origin": self.read("alice/lib"), "upstream": self.read("up/lib")}},
        )

    def test_epc_repo_add_fork_of_an_upstream_the_workspace_lists_itself_names_it_the_upstream_itself(
        self,
    ) -> None:
        self.held_fork()
        self.epc("repo", "add", UPSTREAM, cwd=self.ws)
        ws = self.ws.resolve()
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the workspace holds lib from {UPSTREAM}, the upstream itself; to work in the "
            f"user's fork, list it as origin and {UPSTREAM} as upstream in repos.lib.remotes of "
            f"{ws / 'epicycle.json'}, run `git -C {ws / 'main' / 'lib'} remote "
            f"set-url origin <fork>` to point the checkout at the fork, then run `epc sync`\n",
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_repo_add_fork_of_an_upstream_the_workspace_lists_in_another_url_form_names_it_the_upstream_itself(
        self,
    ) -> None:
        self.held_fork()
        data = self.config()
        data["repos"]["lib"] = {"remotes": {"origin": "git@github.com:up/lib.git"}}
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        ws = self.ws.resolve()
        self.assertEqual(
            self.refused("--fork", UPSTREAM, cwd=self.ws),
            f"epc repo add: the workspace holds lib from {UPSTREAM}, the upstream itself; to work in the "
            f"user's fork, list it as origin and {UPSTREAM} as upstream in repos.lib.remotes of "
            f"{ws / 'epicycle.json'}, run `git -C {ws / 'main' / 'lib'} remote "
            f"set-url origin <fork>` to point the checkout at the fork, then run `epc sync`\n",
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_repo_add_fork_of_an_upstream_the_workspace_lists_in_another_url_form_names_the_repo_it_lists_and_clones_no_second_fork(
        self,
    ) -> None:
        self.held_fork()
        self.add()
        data = self.config()
        data["repos"]["lib"]["remotes"]["upstream"] = "git@github.com:Up/lib"
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        before, asked = snapshot(self.outside), len(self.host.authorizations)
        self.add()
        self.assertEqual(
            self.refused("--fork", f"up-lib={UPSTREAM}", cwd=self.ws),
            f"epc repo add: the workspace holds {UPSTREAM} as lib\n",
        )
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(len(self.host.authorizations), asked)
        self.assertEqual(list(self.config()["repos"]), ["app", "lib"])

    def test_epc_repo_add_fork_of_a_listed_upstream_named_in_another_case_names_the_repo_it_lists(
        self,
    ) -> None:
        self.held_fork()
        self.add()
        data = self.config()
        data["repos"]["lib"]["remotes"]["upstream"] = UPSTREAM
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--fork", "https://github.com/UP/LIB/", cwd=self.ws),
            "epc repo add: the workspace holds https://github.com/UP/LIB/ as lib\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_fork_of_an_upstream_listed_as_another_repos_origin_in_another_url_form_names_that_repo(
        self,
    ) -> None:
        self.held_fork()
        data = self.config()
        data["repos"]["lib"] = {"remotes": {"origin": "git@github.com:up/lib.git"}}
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        self.assertEqual(
            self.refused("--fork", f"up-lib={UPSTREAM}", cwd=self.ws),
            f"epc repo add: the workspace holds {UPSTREAM} as lib\n",
        )
        self.assertEqual(self.host.writes, [])
        self.assertFalse((self.ws / "main" / "up-lib").exists())

    def test_epc_repo_add_fork_notes_that_a_fork_it_makes_starts_with_its_actions_off(self) -> None:
        self.host.forkable("up/lib", "alice/lib")
        notes = [line for line in self.add().splitlines() if "made the fork" in line]
        self.assertEqual(
            notes,
            [
                "epc: made the fork alice/lib of up/lib; its Actions start off: turn them on at "
                "https://github.com/alice/lib/actions where its workflows should run"
            ],
        )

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

    def test_epc_repo_add_fork_prints_the_apps_install_page_for_a_fork_it_makes_where_the_agents_have_an_app(
        self,
    ) -> None:
        self.with_app(installed=["up/lib"])
        self.host.forkable("up/lib", "alice/lib")
        self.assertIn(
            "epc: the agents' app agents is not installed on alice/lib; install the app at "
            "https://github.com/apps/agents/installations/new",
            self.add().splitlines(),
        )

    def test_epc_repo_add_fork_reads_the_apps_installation_on_a_fork_it_makes_once_the_host_serves_it(
        self,
    ) -> None:
        self.with_app(installed=["up/lib"])
        self.host.forkable("up/lib", "alice/lib", unserved=2)
        self.add()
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
            mock.patch.object(workspace, "FORK_WAIT", 0),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(workspace.Failure),
        ):
            workspace.repo_add([UPSTREAM], cwd=self.ws, fork=True)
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

    def test_a_second_epc_repo_add_fork_changes_no_file_and_asks_the_host_nothing(self) -> None:
        self.held_fork()
        self.add()
        before, asked = snapshot(self.outside), len(self.host.authorizations)
        self.add()
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(len(self.host.authorizations), asked)

    def test_epc_sync_after_epc_repo_add_fork_names_no_remote_of_the_new_repo(self) -> None:
        self.held_fork()
        self.add()
        out = self.epc("sync", cwd=self.ws).stdout
        self.assertNotIn("the remote", out)


if __name__ == "__main__":
    unittest.main()
