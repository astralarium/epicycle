"""epc convert (bin/epc, lib/epicycle/workspace.py): a workspace built around checkouts in place.

The fixture kit is the one tests/test_clone.py builds: a stub bin/epc tagged v0.9.0 and v0.10.0,
served by a local bare remote and by file:// archives. Each test clones projects from their own
bare remotes into a folder, then converts them; the project's setup logs its directory.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_clone import SETUP, STUB, release_kit, snapshot
from test_epicycle import ENV, EPC, ROOT, git, run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks, workspace  # noqa: E402


# The harness files a workspace of the fixture kit holds at its root (lib/epicycle/harness.py).
HARNESS = [".claude", ".codex", ".gitignore", ".ignore", ".vscode", "AGENTS.md", "CLAUDE.md"]


def setUpModule():
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-convert-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)


def tearDownModule():
    shutil.rmtree(TMP)


def without(tree, *prefixes):
    """tree, a snapshot, without the paths under prefixes."""
    return {path: entry for path, entry in tree.items()
            if not any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)}


def unrefreshed(tree, git_dir):
    """tree, a snapshot, without what a git read rewrites in git_dir: its index and its own mtime."""
    tree = without(tree, f"{git_dir}/index")
    content, mode, _ = tree[git_dir]
    return dict(tree, **{git_dir: (content, mode, None)})


def unstamped(tree, folder):
    """tree, a snapshot, without the mtime of folder."""
    content, mode, _ = tree[folder]
    return dict(tree, **{folder: (content, mode, None)})


class ConvertTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.log = self.dir / "setup.log"
        self.env = dict(ENV, EPICYCLE_CACHE=str(self.dir / "cache"), EPICYCLE_REMOTE=str(KIT_REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{ARCHIVES}/{{commit}}.tar.gz", KIT_TEST_LOG=str(self.log))
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def remote(self, config=None, name="app", files=None):
        """A bare remote of a project name on main; config, its epicycle.json; files, path ->
        source file copied in."""
        source = self.dir / f"{name}-source"
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        if config is not None:
            (source / "epicycle.json").write_text(json.dumps(config))
        for path, copied in (files or {}).items():
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(copied, source / path)
        (source / "README.md").write_text(f"# {name}\n")
        (source / "src").mkdir()
        (source / "src" / "code.txt").write_text("code\n")
        (source / ".gitignore").write_text("*.log\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def pinned(self, name="app"):
        return self.remote({"version": "v0.9.0", "commit": COMMITS["v0.9.0"], "check": "true",
                            "checkout": {"setup": SETUP}}, name=name)

    def checkout(self, remote, path, env=None):
        run("git", "clone", "-q", remote, path, cwd=self.dir, env=env)
        return path

    def run_convert(self, *args, cwd, env=None):
        return run(sys.executable, "-B", EPC, "convert", *args, cwd=cwd, env=env or self.env, check=False)

    def convert(self, *args, cwd, env=None):
        result = self.run_convert(*args, cwd=cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def refused(self, *args, cwd):
        result = self.run_convert(*args, cwd=cwd)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def config(self, ws):
        return json.loads((ws / "epicycle.json").read_text())

    def hooks_dir(self, checkout):
        return checkout / git("rev-parse", "--git-common-dir", cwd=checkout) / "hooks"

    def test_epc_convert_called_from_a_subfolder_converts_the_checkout_holding_it(self):
        remote = self.pinned()
        app = self.checkout(remote, self.outside / "app")
        self.convert(cwd=app / "src")
        main = app / "main" / "app"
        self.assertTrue((main / ".git").is_dir())
        self.assertEqual((main / "src" / "code.txt").read_text(), "code\n")
        self.assertEqual(sorted(p.name for p in app.iterdir()), sorted([".epicycle", "epicycle.json", "main", *HARNESS]))
        self.assertEqual(self.config(app), {"repos": {"app": {"remotes": {"origin": str(remote)}}},
                                            "version": "v0.9.0", "commit": COMMITS["v0.9.0"]})
        self.assertEqual(sorted(p.name for p in (app / ".epicycle").iterdir()), ["v0.9.0"])
        self.assertEqual(self.log.read_text(), f"setup {main}\n")

    def test_epc_convert_moves_a_checkout_into_its_workspace_keeping_uncommitted_ignored_and_stashed_work_and_its_local_branches(self):
        app = self.checkout(self.remote(), self.outside / "app")
        (app / "src" / "code.txt").write_text("stashed\n")
        git("stash", "push", "-q", "-m", "kept", cwd=app)
        git("switch", "-q", "-c", "topic", cwd=app)
        (app / "topic.txt").write_text("topic\n")
        git("add", "topic.txt", cwd=app)
        git("commit", "-qm", "feat: topic", cwd=app)
        git("config", "--local", "fixture.key", "kept", cwd=app)
        (app / "README.md").write_text("# changed\n")
        git("add", "README.md", cwd=app)
        (app / "src" / "code.txt").write_text("unstaged\n")
        (app / "untracked.txt").write_text("untracked\n")
        (app / "debug.log").write_text("ignored\n")
        status = git("status", "--porcelain", "--ignored", cwd=app)
        before = snapshot(app)
        self.convert(cwd=app)
        main = app / "main" / "app"
        self.assertEqual(without(snapshot(main), ".git/index"), without(before, ".git/index"))
        self.assertEqual(git("status", "--porcelain", "--ignored", cwd=main), status)
        self.assertEqual(git("stash", "list", "--format=%s", cwd=main), "On main: kept")
        self.assertEqual(git("branch", "--format=%(refname:short)", cwd=main).splitlines(), ["main", "topic"])
        self.assertEqual(git("config", "--local", "fixture.key", cwd=main), "kept")

    def test_epc_convert_repairs_and_lists_the_linked_worktrees_leaving_them_in_place(self):
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        inside = app / "trees" / "inner"
        git("worktree", "add", "-q", "-b", "feat/inner", inside, cwd=app)
        out = self.convert(cwd=app).stdout
        main = app / "main" / "app"
        moved = main / "trees" / "inner"
        self.assertIn(f"epc: the linked worktree {beside} stays where it is\n", out)
        self.assertIn(f"epc: the linked worktree {inside} moved with the checkout to {moved}\n", out)
        for worktree, branch in ((beside, "feat/beside"), (moved, "feat/inner")):
            with self.subTest(worktree=worktree.name):
                self.assertEqual(git("branch", "--show-current", cwd=worktree), branch)
                common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=worktree))
                self.assertEqual(common, main / ".git")
        listed = git("worktree", "list", "--porcelain", cwd=main)
        self.assertEqual([line for line in listed.splitlines() if line.startswith("worktree ")],
                         [f"worktree {main}", f"worktree {beside}", f"worktree {moved}"])
        self.assertNotIn("prunable", listed)

    def test_epc_convert_names_the_move_into_the_workspace_of_a_linked_worktree_outside_it_and_epc_convert_there_names_it_too(self):
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        move = (f"mkdir -p {app / 'feat-beside'} && "
                f"git -C {app / 'main' / 'app'} worktree move {beside} {app / 'feat-beside' / 'app'}")
        out = self.convert(cwd=app).stdout
        self.assertIn(f"epc: the linked worktree {beside} sits outside the workspace, where its hooks refuse to run; "
                      f"move it in: {move}\n", out)
        self.assertIn(f"move it in: {move}\n", self.convert(cwd=app).stdout)
        before = snapshot(self.outside)
        self.assertEqual(self.refused(cwd=beside),
                         f"epc convert: {beside} is a linked worktree of a workspace's primary checkout; move it into "
                         f"the workspace: {move}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_names_what_of_the_repos_own_agent_setup_stays_in_its_checkout(self):
        app = self.checkout(self.remote(), self.outside / "app")
        out = self.convert(cwd=app).stdout
        self.assertIn(f"epc: a session at {app} loads the workspace's harness; each repo's own "
                      ".claude/settings.json, .claude/settings.local.json, .claude/commands, .claude/rules, .mcp.json "
                      "and CLAUDE.md text beyond @AGENTS.md stay in its checkout under main", out)

    def test_epc_convert_refuses_a_pin_that_cannot_run_before_anything_moves(self):
        for name, config in (("mismatch", {"version": "v0.9.0", "commit": COMMITS["v0.10.0"], "check": "true"}),
                             ("absent", {"version": "v0.8.0", "check": "true"})):
            with self.subTest(name):
                app = self.checkout(self.remote(config, name=name), self.outside / name)
                before = snapshot(self.outside)
                stderr = self.refused(cwd=app)
                self.assertRegex(stderr, r"^epc convert: (v0\.9\.0 points at|.* has no tag v0\.8\.0)")
                self.assertEqual(snapshot(self.outside), before)
                self.assertFalse((self.dir / "cache" / f"{COMMITS['v0.10.0']}").exists())

    def test_epc_convert_beside_a_folder_it_cannot_write_refuses_naming_it_before_anything_moves(self):
        folder = self.outside / "locked"
        folder.mkdir()
        app = self.checkout(self.pinned(), folder / "app")
        before = snapshot(self.outside)
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        stderr = self.refused(cwd=app)
        self.assertTrue(stderr.startswith(f"epc convert: cannot place the version folder of v0.9.0 beside {app}, "
                                          "and moved nothing: "), stderr)
        folder.chmod(0o755)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_turns_a_folder_of_checkouts_into_a_several_repo_workspace(self):
        folder = self.outside / "project"
        folder.mkdir()
        app_remote, lib_remote = self.pinned(), self.pinned(name="lib")
        self.checkout(app_remote, folder / "app")
        self.checkout(lib_remote, folder / "lib")
        (folder / "notes.txt").write_text("notes\n")
        self.convert("project", cwd=self.outside)
        for name in ("app", "lib"):
            with self.subTest(repo=name):
                self.assertTrue((folder / "main" / name / ".git").is_dir())
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         sorted([".epicycle", "epicycle.json", "main", "notes.txt", *HARNESS]))
        self.assertEqual(self.config(folder)["repos"],
                         {"app": {"remotes": {"origin": str(app_remote)}},
                          "lib": {"remotes": {"origin": str(lib_remote)}}})
        self.assertEqual(sorted(self.log.read_text().splitlines()),
                         [f"setup {folder / 'main' / 'app'}", f"setup {folder / 'main' / 'lib'}"])

    def test_epc_convert_of_a_folder_holding_a_checkout_named_main_whose_tree_holds_a_sibling_s_name_places_both(self):
        folder = self.outside / "project"
        main = self.checkout(self.remote(files={"lib/notes.txt": STUB}), folder / "main")
        self.checkout(self.remote(name="lib"), folder / "lib")
        self.convert("project", cwd=self.outside)
        self.assertEqual(sorted(p.name for p in main.iterdir()), ["lib", "main"])
        self.assertTrue((main / "main" / "lib" / "notes.txt").is_file())
        self.assertEqual((main / "lib" / "README.md").read_text(), "# lib\n")

    def test_epc_convert_of_a_folder_holding_a_repo_both_beside_and_inside_main_refuses_naming_both(self):
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="other"), folder / "main" / "app")
        before = snapshot(self.outside)
        self.assertEqual(self.refused("project", cwd=self.outside),
                         f"epc convert: {folder / 'app'} and {folder / 'main' / 'app'} each go to "
                         f"{folder / 'main' / 'app'}; rename one, then convert\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_of_a_folder_of_checkouts_inside_another_checkout_refuses_naming_both_readings(self):
        home = self.outside / "home"
        run("git", "init", "-q", "-b", "main", home, cwd=self.outside)
        (home / "profile").write_text("profile\n")
        git("add", "-A", cwd=home)
        git("commit", "-qm", "chore: start", cwd=home)
        folder = home / "projects"
        folder.mkdir()
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        expected = (f"epc convert: {folder} sits in the checkout {home} and holds checkouts of its own: app, lib; "
                    f"convert the checkout: epc convert {home}; convert the folder of checkouts: "
                    f"GIT_CEILING_DIRECTORIES={home} epc convert {folder}\n")
        before = snapshot(self.outside)
        for args, cwd in ((("home/projects",), self.outside), ((), folder)):
            with self.subTest(args=args):
                self.assertEqual(self.refused(*args, cwd=cwd), expected)
                self.assertEqual(snapshot(self.outside), before)
        self.convert(cwd=folder, env=dict(self.env, GIT_CEILING_DIRECTORIES=str(home)))
        self.assertEqual(sorted(p.name for p in (folder / "main").iterdir()), ["app", "lib"])
        self.assertTrue((home / ".git").is_dir())

    def test_epc_convert_from_a_linked_worktree_refuses_naming_its_primary_checkout(self):
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        before = snapshot(self.outside)
        self.assertEqual(self.refused(cwd=beside),
                         f"epc convert: {beside} is a linked worktree; convert its primary checkout: "
                         f"epc convert {app}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_submodule_and_a_separate_git_dir_clone_as_no_primary_checkout(self):
        app = self.checkout(self.remote(), self.outside / "app")
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", self.remote(name="lib"), "lib", cwd=app)
        separate = self.outside / "separate"
        run("git", "clone", "-q", "--separate-git-dir", self.dir / "separate.git", self.remote(name="sep"), separate,
            cwd=self.dir)
        before = snapshot(self.outside)
        for checkout in (app / "lib", separate):
            with self.subTest(checkout=checkout.name):
                self.assertEqual(self.refused(cwd=checkout),
                                 f"epc convert: {checkout} is no primary checkout: its .git is a file; convert a "
                                 "checkout whose .git is a folder\n")
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_repo_whose_core_bare_is_true_in_its_config_or_its_config_worktree_naming_it_a_bare_repo_before_anything_moves(self):
        remote = self.remote()
        for where in ("config", "config.worktree"):
            with self.subTest(where=where):
                proj = self.outside / where
                run("git", "clone", "-q", "--bare", remote, proj / ".git", cwd=self.dir)
                if where == "config.worktree":
                    git("config", "extensions.worktreeConfig", "true", cwd=proj / ".git")
                    git("config", "--unset", "core.bare", cwd=proj / ".git")
                    git("config", "--worktree", "core.bare", "true", cwd=proj / ".git")
                    self.assertTrue((proj / ".git" / "config.worktree").is_file())
                feature = proj / "feature"
                git("worktree", "add", "-q", "-b", "feat/x", feature, cwd=proj / ".git")
                before = snapshot(self.outside)
                for cwd in (proj, feature):
                    held = "" if cwd == proj else f"the repo of {feature}, "
                    common = proj / ".git" if cwd == proj else f"{proj / '.git'},"
                    self.assertEqual(self.refused(cwd=cwd),
                                     f"epc convert: {held}{common} is a bare repo, which holds no working tree to "
                                     "convert; clone it into a checkout, then convert that\n")
                    self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_bare_clone_and_a_checkout_whose_git_file_names_a_bare_repo_alone_or_in_a_folder_of_checkouts_naming_each_a_bare_repo(self):
        remote = self.remote()
        clone = self.outside / "clone.git"
        run("git", "clone", "-q", "--bare", remote, clone, cwd=self.dir)
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", remote, proj / ".bare", cwd=self.dir)
        (proj / ".git").write_text("gitdir: ./.bare\n")
        git("worktree", "add", "-q", "-b", "feat/x", proj / "feature", cwd=proj)
        self.checkout(self.remote(name="web"), self.outside / "web")
        before = snapshot(self.outside)
        bare = ", which holds no working tree to convert; clone it into a checkout, then convert that"
        expected = {clone: f"{clone} is a bare repo{bare}",
                    proj: f"the repo of {proj}, {proj / '.bare'}, is a bare repo{bare}",
                    proj / "feature": f"the repo of {proj / 'feature'}, {proj / '.bare'}, is a bare repo{bare}",
                    self.outside: f"{clone} is a bare repo{bare}; the repo of {proj}, {proj / '.bare'}, is a bare "
                                  f"repo{bare}"}
        for cwd, named in expected.items():
            with self.subTest(cwd=cwd.name):
                self.assertEqual(self.refused(cwd=cwd), f"epc convert: {named}\n")
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_names_the_branch_folder_of_a_linked_worktree_outside_the_workspace_under_the_reftable_ref_format(self):
        source = self.dir / "reftable" / "app"
        made = run("git", "init", "-q", "--ref-format=reftable", "-b", "main", source, cwd=self.dir, check=False)
        if made.returncode != 0:
            self.skipTest(f"this git lacks the reftable ref format: {made.stderr.strip()}")
        git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=source)
        app = self.outside / "app"
        run("git", "clone", "-q", "--ref-format=reftable", source, app, cwd=self.dir)
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        self.assertEqual((app / ".git" / "worktrees" / "app-feature" / "HEAD").read_text().strip(),
                         "ref: refs/heads/.invalid")
        move = (f"mkdir -p {app / 'feat-beside'} && "
                f"git -C {app / 'main' / 'app'} worktree move {beside} {app / 'feat-beside' / 'app'}")
        self.assertIn(f"move it in: {move}\n", self.convert(cwd=app).stdout)
        self.assertEqual(self.refused(cwd=beside),
                         f"epc convert: {beside} is a linked worktree of a workspace's primary checkout; move it into "
                         f"the workspace: {move}\n")

    def test_epc_convert_of_several_checkouts_in_one_folder_makes_it_a_workspace_holding_them_and_leaves_its_other_checkouts_in_place(self):
        folder = self.outside / "project"
        app_remote, lib_remote = self.pinned(), self.pinned(name="lib")
        self.checkout(app_remote, folder / "app")
        self.checkout(lib_remote, folder / "lib")
        other = self.checkout(self.remote(name="other"), folder / "other")
        before = snapshot(other)
        out = self.convert("app", "tools=lib", cwd=folder).stdout
        self.assertIn(f"epc: move {folder / 'app'} to {folder / 'main' / 'app'}\n", out)
        self.assertIn(f"epc: move {folder / 'lib'} to {folder / 'main' / 'tools'}\n", out)
        self.assertEqual(sorted(p.name for p in (folder / "main").iterdir()), ["app", "tools"])
        self.assertEqual(self.config(folder)["repos"], {"app": {"remotes": {"origin": str(app_remote)}},
                                                        "tools": {"remotes": {"origin": str(lib_remote)}}})
        self.assertEqual(snapshot(other), before)
        self.assertEqual(sorted(self.log.read_text().splitlines()),
                         [f"setup {folder / 'main' / 'app'}", f"setup {folder / 'main' / 'tools'}"])

    def test_epc_convert_dir_at_an_existing_workspace_adds_the_checkouts_to_it(self):
        ws = self.checkout(self.pinned(), self.outside / "ws")
        self.convert(cwd=ws)
        lib_remote = self.pinned(name="lib")
        lib = self.checkout(lib_remote, self.outside / "elsewhere" / "lib")
        (lib / "work.txt").write_text("uncommitted\n")
        out = self.convert(str(lib), "--dir", "ws", cwd=self.outside).stdout
        self.assertIn(f"epc: the checkouts join the workspace {ws}\n", out)
        self.assertFalse(lib.exists())
        self.assertEqual((ws / "main" / "lib" / "work.txt").read_text(), "uncommitted\n")
        self.assertEqual(self.config(ws), {"repos": {"app": {"remotes": {"origin": str(self.dir / 'app.git')}},
                                                     "lib": {"remotes": {"origin": str(lib_remote)}}},
                                           "version": "v0.9.0", "commit": COMMITS["v0.9.0"]})
        self.assertIn(f"setup {ws / 'main' / 'lib'}", self.log.read_text().splitlines())
        before = snapshot(self.outside)
        self.convert("ws/main/lib", "--dir", "ws", cwd=self.outside)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_prints_each_move_each_refusal_with_its_fix_and_the_by_hand_updates_and_changes_no_file(self):
        folder = self.outside / "project"
        app = self.checkout(self.pinned(), folder / "app")
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        beside = self.outside / "lib-feature"
        git("worktree", "add", "-q", "--lock", "--reason", "on a drive", "-b", "feat/beside", beside, cwd=lib)
        before = snapshot(self.outside)
        result = self.run_convert("app", "lib", "--dry-run", cwd=folder)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        out = result.stdout
        self.assertIn(f"epc: {folder} becomes the workspace\n", out)
        self.assertIn(f"epc: move {app} to {folder / 'main' / 'app'}\n", out)
        self.assertIn(f"epc: move {lib} to {folder / 'main' / 'lib'}\n", out)
        self.assertIn("epc: pin the workspace at v0.9.0\n", out)
        self.assertIn(f"epc: refused: the worktree {beside} is locked (on a drive); unlock it: "
                      f"git worktree unlock {beside}\n", out)
        self.assertIn("epc: update by hand the absolute paths naming the old checkout paths", out)
        self.assertIn(f"epc: open sessions at {folder}, the workspace\n", out)
        self.assertEqual(result.stderr, "epc convert: the dry run changed nothing; 1 refused, each named above with "
                                        "its fix\n")
        self.assertEqual(snapshot(self.outside), before)
        git("worktree", "unlock", beside, cwd=lib)
        before = snapshot(self.outside)
        out = self.convert("--dry-run", cwd=app, env=dict(self.env, EPICYCLE_REMOTE=str(self.dir / "absent.git"))).stdout
        self.assertIn(f"epc: move {app} to {app / 'main' / 'app'}\n", out)
        self.assertIn(f"epc: open sessions at {app}; they keep their path, and with it their memory\n", out)
        self.assertTrue(out.endswith("epc: a dry run: changed nothing\n"), out)
        self.assertEqual(snapshot(self.outside), before)
        self.assertFalse((self.dir / "cache").exists())

    def test_epc_convert_of_several_checkouts_one_of_them_main_moves_main_into_place_first(self):
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "app")
        main = self.checkout(self.remote(name="core"), folder / "main")
        self.convert("app", "main", cwd=folder)
        self.assertEqual(sorted(p.name for p in (folder / "main").iterdir()), ["app", "core"])
        self.assertEqual((folder / "main" / "core" / "README.md").read_text(), "# core\n")
        self.assertEqual((folder / "main" / "app" / "README.md").read_text(), "# app\n")
        self.assertFalse(app.exists())
        self.assertEqual(sorted(self.config(folder)["repos"]), ["app", "core"])
        self.assertFalse((main / "core" / "app").exists())

    def test_epc_convert_of_several_checkouts_refuses_a_main_it_leaves_in_place_before_anything_moves(self):
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        main = self.checkout(self.remote(name="core"), folder / "main")
        before = snapshot(self.outside)
        refusal = (f"{main} exists, where the workspace holds its primary checkouts; move it aside, or convert it "
                   f"too: epc convert <path>... {main}")
        result = self.run_convert("app", "lib", "--dry-run", cwd=folder)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"epc: refused: {refusal}\n", result.stdout)
        self.assertEqual(self.refused("app", "lib", cwd=folder), f"epc convert: {refusal}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_names_every_refusal_of_checkouts_it_cannot_place(self):
        bare = self.outside / "one" / "bare.git"
        run("git", "clone", "-q", "--bare", self.remote(), bare, cwd=self.dir)
        lib = self.checkout(self.remote(name="lib"), self.outside / "two" / "lib")
        app = self.checkout(self.remote(name="web"), self.outside / "three" / "web")
        missing = self.outside / "absent"
        before = snapshot(self.outside)
        result = self.run_convert(str(bare), str(lib), str(app), str(missing), "--dry-run", cwd=self.outside)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("epc: the workspace's folder is unknown\n", result.stdout)
        self.assertIn(f"epc: refused: {bare} {workspace.BARE}\n", result.stdout)
        self.assertIn(f"epc: refused: {missing} is no git checkout; name a checkout's folder\n", result.stdout)
        self.assertIn(f"epc: refused: the checkouts sit in {self.outside / 'three'}, {self.outside / 'two'}; name the "
                      "workspace's folder: --dir <dir>\n", result.stdout)
        self.assertEqual(result.stderr, "epc convert: the dry run changed nothing; 3 refused, each named above with "
                                        "its fix\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_of_a_checkout_without_an_origin_names_that_refusal_alone(self):
        app = self.checkout(self.pinned(), self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        result = self.run_convert("--dry-run", cwd=app)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"epc: refused: {app} has no origin; add it: git -C {app} remote add origin <url>\n",
                      result.stdout)
        self.assertNotIn("holds no repos", result.stdout)
        self.assertEqual(result.stderr, "epc convert: the dry run changed nothing; 1 refused, each named above with "
                                        "its fix\n")

    def test_epc_convert_of_several_checkouts_takes_a_plain_main_folder_and_refuses_a_main_file(self):
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        (folder / "main").write_text("a file\n")
        self.assertEqual(self.refused("app", "lib", cwd=folder),
                         f"epc convert: {folder / 'main'} exists, where the workspace holds its primary checkouts; "
                         "move it aside, then convert\n")
        (folder / "main").unlink()
        (folder / "main").mkdir()
        self.convert("app", "lib", cwd=folder)
        self.assertEqual(sorted(p.name for p in (folder / "main").iterdir()), ["app", "lib"])

    def test_a_failed_move_of_several_checkouts_puts_every_checkout_back(self):
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "app")
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        before = snapshot(self.outside)
        rename = os.rename
        calls = []

        def failing(source, target):
            calls.append(target)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            rename(source, target)

        moves = [workspace.Move("app", app, folder / "main" / "app"), workspace.Move("lib", lib, folder / "main" / "lib")]
        with mock.patch.object(workspace.os, "rename", failing):
            with self.assertRaises(workspace.Failure) as raised:
                workspace.move_checkouts(moves)
        self.assertEqual(str(raised.exception), "cannot move the checkouts, and moved none: [Errno 28] No space left on "
                                                "device")
        self.assertEqual(unstamped(snapshot(self.outside), "project"), unstamped(before, "project"))

    def test_a_move_interrupted_between_its_two_renames_puts_the_checkout_back(self):
        app = self.checkout(self.remote(), self.outside / "app")
        before = snapshot(self.outside)
        rename = os.rename
        calls = []

        def interrupted(source, target):
            calls.append(target)
            if len(calls) == 2:
                raise KeyboardInterrupt
            rename(source, target)

        with mock.patch.object(workspace.os, "rename", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                workspace.move_checkouts([workspace.Move("app", app, app / "main" / "app")])
        self.assertEqual(snapshot(self.outside), before)

    def test_a_move_that_cannot_move_back_names_the_checkout_left_moved(self):
        app = self.checkout(self.remote(), self.outside / "app")
        rename = os.rename
        calls = []

        def failing(source, target):
            calls.append(target)
            if len(calls) >= 2:
                raise OSError(28, "No space left on device")
            rename(source, target)

        parked = self.outside / ".app.epicycle-move"
        with mock.patch.object(workspace.os, "rename", failing):
            with self.assertRaises(workspace.Failure) as raised:
                workspace.move_checkouts([workspace.Move("app", app, app / "main" / "app")])
        self.assertEqual(str(raised.exception), "cannot move the checkouts ([Errno 28] No space left on device), "
                                                f"and these stay moved: {app} sits at {parked}")
        self.assertTrue((parked / ".git").is_dir())

    def test_epc_convert_refuses_a_checkout_in_the_middle_of_a_rebase(self):
        app = self.checkout(self.remote(), self.outside / "app")
        git("switch", "-q", "-c", "topic", cwd=app)
        (app / "README.md").write_text("# topic\n")
        git("commit", "-qam", "feat: topic", cwd=app)
        git("switch", "-q", "main", cwd=app)
        (app / "README.md").write_text("# main\n")
        git("commit", "-qam", "feat: main", cwd=app)
        self.assertEqual(run("git", "rebase", "-q", "topic", cwd=app, check=False).returncode, 1)
        before = snapshot(self.outside)
        self.assertEqual(self.refused(cwd=app),
                         f"epc convert: {app} is in the middle of a rebase; finish or abort it, then convert\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_checkout_with_a_locked_worktree_before_anything_moves(self):
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "--lock", "--reason", "on a drive", "-b", "feat/beside", beside, cwd=app)
        before = snapshot(self.outside)
        self.assertEqual(self.refused(cwd=app), f"epc convert: the worktree {beside} is locked (on a drive); "
                                                f"unlock it: git worktree unlock {beside}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_worktree_holding_submodules_whose_way_to_its_git_dir_the_move_changes(self):
        app = self.checkout(self.remote(), self.outside / "app")
        submodules = ("-c", "protocol.file.allow=always")
        git(*submodules, "submodule", "add", "-q", self.remote(name="sub"), "sub", cwd=app)
        git("commit", "-qm", "feat: sub", cwd=app)
        beside, inside = self.outside / "app-feature", app / "trees" / "inner"
        for worktree, branch in ((beside, "feat/beside"), (inside, "feat/inner")):
            git("worktree", "add", "-q", "-b", branch, worktree, cwd=app)
            git(*submodules, "submodule", "update", "-q", "--init", cwd=worktree)
        before = snapshot(self.outside)
        self.assertEqual(self.refused(cwd=app),
                         f"epc convert: the worktree {beside} holds submodules, which lose their git dirs in the "
                         f"move; deinit them: git -C {beside} submodule deinit --all, then convert\n")
        self.assertEqual(snapshot(self.outside), before)
        git("submodule", "deinit", "-q", "--all", cwd=beside)
        self.convert(cwd=app)
        self.assertEqual(git("status", "--porcelain", cwd=app / "main" / "app" / "trees" / "inner"), "")

    def test_epc_convert_names_each_relative_remote_url_with_the_path_it_named_before_the_move(self):
        remote, upstream = self.remote(), self.remote(name="upstream")
        app = self.checkout(remote, self.outside / "app")
        relative = os.path.relpath(upstream, app)
        git("remote", "add", "upstream", relative, cwd=app)
        git("remote", "add", "mirror", "host.invalid:app.git", cwd=app)
        out = self.convert(cwd=app).stdout
        fix = f"git -C {app / 'main' / 'app'} remote set-url upstream {upstream}"
        self.assertIn(f"epc: the remote upstream of app names {relative}, relative to {app}; point it at {upstream}: "
                      f"{fix}\n", out)
        self.assertNotIn("the remote origin", out)
        self.assertNotIn("the remote mirror", out)
        self.assertEqual(self.config(app)["repos"]["app"]["remotes"]["upstream"], relative)
        run("sh", "-c", fix, cwd=self.dir)
        git("fetch", "-q", "upstream", cwd=app / "main" / "app")

    def test_epc_convert_records_each_remote_of_the_checkout(self):
        remote, upstream = self.remote(), self.remote(name="upstream")
        app = self.checkout(remote, self.outside / "app")
        git("remote", "add", "upstream", upstream, cwd=app)
        git("remote", "add", "mirror", "https://example.invalid/app.git", cwd=app)
        self.convert(cwd=app)
        self.assertEqual(self.config(app)["repos"], {"app": {"remotes": {
            "origin": str(remote), "mirror": "https://example.invalid/app.git", "upstream": str(upstream)}}})

    def test_epc_convert_refuses_two_checkouts_with_one_origin_before_anything_moves(self):
        folder = self.outside / "project"
        remote = self.remote()
        self.checkout(remote, folder / "app")
        self.checkout(remote, folder / "copy")
        before = snapshot(self.outside)
        self.assertEqual(self.refused("project", cwd=self.outside),
                         f"epc convert: repos app and copy share the origin {remote}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_of_the_kits_own_checkout_pins_the_workspace_to_main_and_fetches_nothing(self):
        remote = self.remote({"check": "true"}, name="kit", files={"bin/epc": STUB})
        kit = self.checkout(remote, self.outside / "kit")
        self.env.update(EPICYCLE_REMOTE=str(self.dir / "absent.git"),
                        EPICYCLE_ARCHIVE=f"file://{self.dir}/absent/{{commit}}.tar.gz")
        self.convert(cwd=kit)
        self.assertEqual({k: v for k, v in self.config(kit).items() if k != "repos"}, {"version": "main"})
        self.assertTrue((kit / "main" / "kit" / "bin" / "epc").is_file())
        self.assertFalse((kit / ".epicycle").exists())
        self.assertFalse((self.dir / "cache").exists())

    def test_epc_convert_of_a_repo_holding_epicycle_json_writes_the_shims_and_unsets_its_core_hookspath(self):
        app = self.checkout(self.pinned(), self.outside / "app")
        git("config", "--local", "core.hooksPath", ".githooks", cwd=app)
        out = self.convert(cwd=app).stdout
        main = app / "main" / "app"
        self.assertIn("unset core.hooksPath, which held .githooks\n", out)
        self.assertEqual(run("git", "config", "--local", "core.hooksPath", cwd=main, check=False).stdout, "")
        hooks_dir = self.hooks_dir(main)
        for name in hooks.NAMES:
            with self.subTest(hook=name):
                self.assertEqual((hooks_dir / name).read_text(), hooks.shim(name))
                self.assertTrue(os.access(hooks_dir / name, os.X_OK))

    def test_epc_convert_builds_a_workspace_from_a_repo_holding_no_epicycle_json_and_leaves_its_git_hooks_alone(self):
        app = self.checkout(self.remote(), self.outside / "app")
        git("config", "--local", "core.hooksPath", ".githooks", cwd=app)
        hooks_dir = app / ".git" / "hooks"
        for sample in hooks_dir.iterdir():
            sample.unlink()
        own = "#!/bin/sh\necho own\n"
        (hooks_dir / "pre-commit").write_text(own)
        self.convert(cwd=app)
        main = app / "main" / "app"
        self.assertEqual(git("config", "--local", "core.hooksPath", cwd=main), ".githooks")
        self.assertEqual(sorted(p.name for p in (main / ".git" / "hooks").iterdir()), ["pre-commit"])
        self.assertEqual((main / ".git" / "hooks" / "pre-commit").read_text(), own)
        self.assertEqual({k: v for k, v in self.config(app).items() if k != "repos"},
                         {"version": "v0.10.0", "commit": COMMITS["v0.10.0"]})

    def test_epc_convert_refuses_a_hook_of_the_repos_own_before_anything_moves(self):
        app = self.checkout(self.pinned(), self.outside / "app")
        own = app / ".git" / "hooks" / "pre-commit"
        own.write_text("#!/bin/sh\necho own\n")
        before = snapshot(self.outside)
        self.assertEqual(self.refused(cwd=app),
                         f"epc convert: {own} is a hook of the repo's own; move it aside, then convert\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_a_second_convert_changes_no_file(self):
        app = self.checkout(self.pinned(), self.outside / "app")
        git("worktree", "add", "-q", "-b", "feat/beside", self.outside / "app-feature", cwd=app)
        self.convert(cwd=app)
        before = snapshot(self.outside)
        for cwd in (app, app / "main" / "app" / "src"):
            with self.subTest(cwd=str(cwd.relative_to(app))):
                self.convert(cwd=cwd)
                self.assertEqual(snapshot(self.outside), before)


if __name__ == "__main__":
    unittest.main()
