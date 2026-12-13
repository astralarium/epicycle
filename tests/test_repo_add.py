"""epc repo add (bin/epc, lib/epicycle/workspace.py): a repo joining a workspace.

The fixture kit is the one tests/test_clone.py builds: a stub bin/epc tagged v0.9.0 and v0.10.0,
served by a local bare remote and by file:// archives. Each test builds a workspace with epc clone
from a project's bare remote, then adds another; each project's setup logs its directory.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from test_clone import SETUP, release_kit, snapshot
from test_convert import unrefreshed, unstamped
from test_epicycle import ENV, EPC, ROOT, git, run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402


# git options running none of the shims.
HOOKLESS = ("-c", "core.hooksPath=/dev/null")


def setUpModule():
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-repo-add-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)


def tearDownModule():
    shutil.rmtree(TMP)


class RepoAddTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(KIT_REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz", KIT_TEST_LOG=str(self.log))
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        self.ws = self.outside / "ws"

    def remote(self, name, pinned=True, config=None):
        """A bare remote of a project name on main; pinned, holding an epicycle.json pinning v0.9.0;
        config, holding that epicycle.json in its place."""
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if pinned or config is not None:
            (source / "epicycle.json").write_text(json.dumps(config if config is not None else
                {"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true", "checkout": {"setup": SETUP}}))
        (source / "README.md").write_text(f"# {name}\n")
        (source / ".gitignore").write_text("*.log\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def epc(self, *args, cwd, check=True):
        result = run(sys.executable, "-B", EPC, *args, cwd=cwd, env=self.env, check=False)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def workspace(self, *names):
        """A workspace cloned from the remote of names[0], with each other name added."""
        self.epc("clone", self.remote(names[0]), "--dir", "ws", cwd=self.outside)
        for name in names[1:]:
            self.epc("repo", "add", self.remote(name), cwd=self.ws)
        return self.ws

    def refused(self, *args, cwd):
        result = self.epc("repo", "add", *args, cwd=cwd, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def config(self):
        return json.loads((self.ws / "epicycle.json").read_text())

    def test_epc_repo_add_to_a_one_repo_workspace_moves_no_checkout(self):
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

    def test_epc_repo_add_clones_the_new_repo_beside_the_first_and_lists_it_in_the_workspace_config(self):
        ws = self.workspace("app")
        app_remote = self.config()["repos"]["app"]["remotes"]["origin"]
        lib_remote = self.remote("lib")
        self.epc("repo", "add", lib_remote, cwd=ws)
        lib = ws / "main" / "lib"
        self.assertTrue((lib / ".git").is_dir())
        self.assertEqual((lib / "README.md").read_text(), "# lib\n")
        self.assertEqual(sorted(p.name for p in (ws / "main").iterdir()), ["app", "lib"])
        self.assertEqual(self.config(), {"repos": {"app": {"remotes": {"origin": app_remote}},
                                                   "lib": {"remotes": {"origin": str(lib_remote)}}},
                                         "version": "v0.9.0", "commit": COMMITS["v0.9.0"]})
        self.assertEqual(self.log.read_text().splitlines()[-2:],
                         [f"setup {ws / 'main' / 'app'}", f"setup {lib}"])
        self.assertEqual(self.epc("doctor", cwd=lib).returncode, 0)

    def test_epc_repo_add_sets_remote_origin_gh_resolved_in_a_checkout_with_a_second_remote(self):
        ws = self.workspace("app")
        setup = f"{SETUP} && git remote add upstream https://example.invalid/upstream.git"
        self.epc("repo", "add", self.remote("lib", config={"version": "v0.9.0", "commit": COMMITS["v0.9.0"],
                                                           "check": "true", "checkout": {"setup": setup}}), cwd=ws)
        self.assertEqual(git("config", "--get-regexp", r"^remote\..*\.gh-resolved$", cwd=ws / "main" / "lib"),
                         "remote.origin.gh-resolved base")

    def test_epc_repo_add_writes_the_shims_in_a_new_repo_holding_epicycle_json(self):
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

    def test_epc_repo_add_of_a_url_git_cannot_clone_leaves_the_workspace_as_it_was(self):
        ws = self.workspace("app")
        before = snapshot(self.outside)
        self.assertIn("git clone", self.refused(self.dir / "absent.git", cwd=ws))
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_repo_whose_epicycle_json_the_kit_refuses_naming_it(self):
        ws = self.workspace("app")
        remote = self.remote("lib", config={"check": "true", "extra": 1})
        # the clone, made and removed, touches the folder's mtime
        before = unrefreshed(snapshot(self.outside), "ws/main")
        stderr = self.refused(remote, cwd=ws)
        self.assertTrue(stderr.startswith(f"epc repo add: the repo lib from {remote} cannot join the workspace: "),
                        stderr)
        self.assertIn("'extra'", stderr)
        self.assertEqual(unrefreshed(snapshot(self.outside), "ws/main"), before)
        self.assertNotIn("lib", self.config()["repos"])

    def test_epc_repo_add_refuses_a_name_another_repo_holds_ignoring_case(self):
        ws = self.workspace("app")
        remote = self.remote("lib")
        before = snapshot(self.outside)
        self.assertEqual(self.refused(f"APP={remote}", cwd=ws),
                         f"epc repo add: the workspace holds app, one name with APP ignoring case; name the new repo: "
                         f"epc repo add {self.dir.name}-APP={remote}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_an_origin_another_repo_holds(self):
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["remotes"]["origin"]
        before = snapshot(self.outside)
        self.assertEqual(self.refused(f"other={origin}", cwd=ws), f"epc repo add: the workspace holds {origin} as app\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_name_holding_a_character_outside_letters_digits_dot_underscore_and_hyphen(self):
        ws = self.workspace("app")
        before = snapshot(self.outside)
        self.assertEqual(self.refused(f"my lib={self.remote('lib')}", cwd=ws),
                         "epc repo add: 'my lib' names no repo folder: letters, digits, ., _ and -, opening with "
                         "neither . nor -\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_clones_several_repos_and_lists_each_in_the_workspace_config(self):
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

    def test_epc_repo_add_takes_the_name_before_an_equals_sign(self):
        ws = self.workspace("app")
        lib = self.remote("lib")
        self.epc("repo", "add", f"tools={lib}", cwd=ws)
        self.assertEqual((ws / "main" / "tools" / "README.md").read_text(), "# lib\n")
        self.assertEqual(self.config()["repos"]["tools"], {"remotes": {"origin": str(lib)}})
        self.assertNotIn("lib", self.config()["repos"])

    def test_epc_repo_add_with_one_failing_repo_lists_none_and_leaves_no_clone(self):
        ws = self.workspace("app")
        lib = self.remote("lib")
        bad = self.remote("bad", config={"check": "true", "unknown": 1})
        before = snapshot(self.outside)
        stderr = self.refused(lib, bad, cwd=ws)
        self.assertTrue(stderr.startswith(f"epc repo add: the repo bad from {bad} cannot join the workspace: "), stderr)
        # ws/main alone changes its mtime: the clones came and went.
        self.assertEqual(unstamped(snapshot(self.outside), "ws/main"), unstamped(before, "ws/main"))
        self.assertEqual(list(self.config()["repos"]), ["app"])

    def test_epc_repo_add_outside_a_workspace_refuses_naming_epc_clone(self):
        remote = self.remote("lib")
        self.assertEqual(self.refused(remote, cwd=self.outside),
                         f"epc repo add: runs inside a workspace; build one from the repo: epc clone {remote}\n")

    def test_epc_repo_add_to_an_empty_workspace_clones_the_repo_into_main(self):
        ws = self.outside / "empty"
        ws.mkdir()
        (ws / "epicycle.json").write_text(json.dumps({"repos": {}, "version": "v0.9.0", "commit": COMMITS["v0.9.0"]}))
        remote = self.remote("lib")
        self.epc("repo", "add", remote, cwd=ws)
        self.assertTrue((ws / "main" / "lib" / ".git").is_dir())
        self.assertEqual(json.loads((ws / "epicycle.json").read_text())["repos"],
                         {"lib": {"remotes": {"origin": str(remote)}}})

    def test_epc_repo_add_beside_a_listed_repo_whose_primary_checkout_is_absent_adds_the_repo(self):
        ws = self.workspace("app")
        data = self.config()
        data["repos"]["docs"] = {"remotes": {"origin": "https://example.invalid/docs.git"},
                                 "check": "true", "checkout": {"setup": "true"}}
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.epc("repo", "add", self.remote("lib"), cwd=ws)
        self.assertTrue((ws / "main" / "lib" / ".git").is_dir())
        self.assertFalse((ws / "main" / "docs").exists())
        self.assertEqual(list(self.config()["repos"]), ["app", "docs", "lib"])

    def test_a_second_repo_add_changes_no_file(self):
        ws = self.workspace("app")
        remote = self.remote("lib")
        self.epc("repo", "add", remote, cwd=ws)
        before = snapshot(self.outside)
        self.epc("repo", "add", remote, cwd=ws / "main" / "lib")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_repo_add_refuses_a_name_the_workspace_holds_suggesting_the_owner_prefixed_name(self):
        ws = self.workspace("app")
        origin = self.config()["repos"]["app"]["remotes"]["origin"]
        other = self.dir / "other"
        shutil.copytree(self.remote("lib"), other / "app.git")
        before = snapshot(self.outside)
        self.assertEqual(self.refused(other / "app.git", cwd=ws),
                         f"epc repo add: the workspace holds app from {origin}, and {other / 'app.git'} is another "
                         f"origin; name the new repo: epc repo add other-app={other / 'app.git'}\n")
        self.assertEqual(snapshot(self.outside), before)
        self.epc("repo", "add", f"other-app={other / 'app.git'}", cwd=ws)
        self.assertTrue((ws / "main" / "other-app" / ".git").is_dir())


if __name__ == "__main__":
    unittest.main()
