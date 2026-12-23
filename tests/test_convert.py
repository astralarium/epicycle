"""epc convert (bin/epc, lib/epicycle/workspace.py): a workspace built around checkouts in place."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path
from types import FunctionType
from typing import Any
from typing import NoReturn
from unittest import mock

from test_clone import SETUP
from test_clone import STUB
from test_clone import release_kit
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import EPC
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import hooks  # noqa: E402
from epicycle import workspace  # noqa: E402

# The harness files a workspace of the fixture kit holds at its root (lib/epicycle/harness.py).
HARNESS = [".claude", ".codex", ".gitignore", ".ignore", ".vscode", "AGENTS.md", "CLAUDE.md"]

# What snapshot returns, and the same with a mtime left out.
Snapshot = dict[str, tuple["str | bytes | None", int, int]]
Unstamped = dict[str, tuple["str | bytes | None", int, "int | None"]]


# setUpModule's folder, and the remote, archives and release commits serving the fixture kit.
TMP: Path
KIT_REMOTE: Path
ARCHIVES: Path
COMMITS: dict[str, str]


def setUpModule() -> None:
    global TMP, KIT_REMOTE, ARCHIVES, COMMITS
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-convert-test.")).resolve()
    KIT_REMOTE, ARCHIVES, COMMITS = release_kit(TMP)


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def without(tree: Snapshot, *prefixes: str) -> Snapshot:
    return {
        path: entry
        for path, entry in tree.items()
        if not any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)
    }


def unrefreshed(tree: Snapshot, git_dir: str) -> Unstamped:
    tree = without(tree, f"{git_dir}/index")
    content, mode, _ = tree[git_dir]
    return dict(tree, **{git_dir: (content, mode, None)})


def unstamped(tree: Snapshot, folder: str) -> Unstamped:
    content, mode, _ = tree[folder]
    return dict(tree, **{folder: (content, mode, None)})


def unstamped_files(tree: Snapshot) -> Unstamped:
    return {path: (content, mode, None) for path, (content, mode, _) in tree.items()}


def unstamped_folders(tree: Snapshot) -> Unstamped:
    return {
        path: (content, mode, None if content is None else mtime)
        for path, (content, mode, mtime) in tree.items()
    }


class ConvertTest(unittest.TestCase):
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
        (source / "src").mkdir()
        (source / "src" / "code.txt").write_text("code\n")
        (source / ".gitignore").write_text("*.log\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = self.dir / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def pinned(self, name: str = "app") -> Path:
        return self.remote(
            {
                "version": "v0.9.0",
                "commit": COMMITS["v0.9.0"],
                "check": "true",
                "checkout": {"setup": SETUP},
            },
            name=name,
        )

    def checkout(self, remote: Path, path: Path, env: Mapping[str, str] | None = None) -> Path:
        run("git", "clone", "-q", remote, path, cwd=self.dir, env=env)
        return path

    def run_convert(
        self, *args: object, cwd: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run(
            sys.executable, "-B", EPC, "convert", *args, cwd=cwd, env=env or self.env, check=False
        )

    def convert(
        self, *args: object, cwd: Path, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        result = self.run_convert(*args, cwd=cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def refused(self, *args: object, cwd: Path) -> str:
        result = self.run_convert(*args, cwd=cwd)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def unwritable(self, folder: Path) -> Callable[[], None]:
        """The returned call, also a cleanup, restores the mode it found."""
        mode = stat.S_IMODE(folder.stat().st_mode)
        folder.chmod(mode & ~0o222)
        self.addCleanup(folder.chmod, mode)
        return lambda: folder.chmod(mode)

    def test_a_test_that_takes_a_folders_write_permission_away_leaves_its_mode_as_it_found_it(
        self,
    ) -> None:
        restored, cleaned = self.outside / "restored", self.outside / "cleaned"
        for folder in (restored, cleaned):
            folder.mkdir()
            folder.chmod(0o775)
        # Cleanups run last first: this check follows the restore unwritable registers.
        self.addCleanup(lambda: self.assertEqual(stat.S_IMODE(cleaned.stat().st_mode), 0o775))
        self.unwritable(cleaned)
        self.assertEqual(stat.S_IMODE(cleaned.stat().st_mode), 0o555)
        self.unwritable(restored)()
        self.assertEqual(stat.S_IMODE(restored.stat().st_mode), 0o775)

    def config(self, ws: Path) -> dict[str, Any]:
        return json.loads((ws / "epicycle.json").read_text())

    def hooks_dir(self, checkout: Path) -> Path:
        return checkout / git("rev-parse", "--git-common-dir", cwd=checkout) / "hooks"

    def test_epc_convert_called_from_a_subfolder_converts_the_checkout_holding_it(self) -> None:
        remote = self.pinned()
        app = self.checkout(remote, self.outside / "app")
        self.convert(cwd=app / "src")
        main = app / "main" / "app"
        self.assertTrue((main / ".git").is_dir())
        self.assertEqual((main / "src" / "code.txt").read_text(), "code\n")
        self.assertEqual(
            sorted(p.name for p in app.iterdir()),
            sorted([".epicycle", "epicycle.json", "main", *HARNESS]),
        )
        self.assertEqual(
            self.config(app),
            {
                "repos": {"app": {"remotes": {"origin": str(remote)}}},
                "version": "v0.9.0",
                "commit": COMMITS["v0.9.0"],
            },
        )
        self.assertEqual(sorted(p.name for p in (app / ".epicycle").iterdir()), ["v0.9.0"])
        self.assertEqual(self.log.read_text(), f"setup {main}\n")

    def test_epc_convert_sets_remote_origin_gh_resolved_in_a_checkout_with_a_second_remote(
        self,
    ) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        git("remote", "add", "upstream", "https://example.invalid/upstream.git", cwd=app)
        self.convert(cwd=app)
        main = app / "main" / "app"
        self.assertEqual(
            git("config", "--get-regexp", r"^remote\..*\.gh-resolved$", cwd=main),
            "remote.origin.gh-resolved base",
        )

    def test_epc_convert_moves_a_checkout_into_its_workspace_keeping_uncommitted_ignored_and_stashed_work_and_its_local_branches(
        self,
    ) -> None:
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
        self.assertEqual(
            git("branch", "--format=%(refname:short)", cwd=main).splitlines(), ["main", "topic"]
        )
        self.assertEqual(git("config", "--local", "fixture.key", cwd=main), "kept")

    def test_epc_convert_names_what_of_the_repos_own_agent_setup_stays_in_its_checkout(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        out = self.convert(cwd=app).stdout
        self.assertIn(
            "epc: each repo's own agent settings (.claude/, .mcp.json, CLAUDE.md) load only in sessions opened "
            f"in that repo; move what the workspace needs to {app}\n",
            out,
        )

    def test_epc_convert_refuses_a_pin_that_cannot_run_before_anything_moves(self) -> None:
        for name, config in (
            ("mismatch", {"version": "v0.9.0", "commit": COMMITS["v0.10.0"], "check": "true"}),
            ("absent", {"version": "v0.8.0", "check": "true"}),
        ):
            with self.subTest(name):
                app = self.checkout(self.remote(config, name=name), self.outside / name)
                before = snapshot(self.outside)
                stderr = self.refused(cwd=app)
                self.assertRegex(
                    stderr, r"^epc convert: (v0\.9\.0 points at|.* has no tag v0\.8\.0)"
                )
                self.assertEqual(snapshot(self.outside), before)
                self.assertFalse((self.dir / "cache" / f"{COMMITS['v0.10.0']}").exists())

    def test_epc_convert_beside_a_folder_it_cannot_write_refuses_naming_it_before_anything_moves(
        self,
    ) -> None:
        folder = self.outside / "locked"
        folder.mkdir()
        app = self.checkout(self.pinned(), folder / "app")
        before = snapshot(self.outside)
        writable = self.unwritable(folder)
        stderr = self.refused(cwd=app)
        self.assertTrue(
            stderr.startswith(
                f"epc convert: cannot place the version folder of v0.9.0 beside {app}, "
                "and moved nothing: "
            ),
            stderr,
        )
        writable()
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_turns_a_folder_of_checkouts_into_a_several_repo_workspace(self) -> None:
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
        self.assertEqual(
            sorted(p.name for p in folder.iterdir()),
            sorted([".epicycle", "epicycle.json", "main", "notes.txt", *HARNESS]),
        )
        self.assertEqual(
            self.config(folder)["repos"],
            {
                "app": {"remotes": {"origin": str(app_remote)}},
                "lib": {"remotes": {"origin": str(lib_remote)}},
            },
        )
        self.assertEqual(
            sorted(self.log.read_text().splitlines()),
            [f"setup {folder / 'main' / 'app'}", f"setup {folder / 'main' / 'lib'}"],
        )

    def test_epc_convert_of_a_folder_holding_a_checkout_named_main_whose_tree_holds_a_sibling_s_name_places_both(
        self,
    ) -> None:
        folder = self.outside / "project"
        main = self.checkout(self.remote(files={"lib/notes.txt": STUB}), folder / "main")
        self.checkout(self.remote(name="lib"), folder / "lib")
        self.convert("project", cwd=self.outside)
        self.assertEqual(sorted(p.name for p in main.iterdir()), ["lib", "main"])
        self.assertTrue((main / "main" / "lib" / "notes.txt").is_file())
        self.assertEqual((main / "lib" / "README.md").read_text(), "# lib\n")

    def test_epc_convert_of_a_folder_holding_a_repo_both_beside_and_inside_main_refuses_naming_both(
        self,
    ) -> None:
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="other"), folder / "main" / "app")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("project", cwd=self.outside),
            f"epc convert: {folder / 'app'} and {folder / 'main' / 'app'} each go to "
            f"{folder / 'main' / 'app'}; rename one, then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_of_a_folder_of_checkouts_inside_another_checkout_refuses_naming_both_readings(
        self,
    ) -> None:
        home = self.outside / "home"
        run("git", "init", "-q", "-b", "main", home, cwd=self.outside)
        (home / "profile").write_text("profile\n")
        git("add", "-A", cwd=home)
        git("commit", "-qm", "chore: start", cwd=home)
        folder = home / "projects"
        folder.mkdir()
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        expected = (
            f"epc convert: {folder} sits in the checkout {home} and holds checkouts of its own: app, lib; "
            f"to convert the checkout, run `epc convert {home}`; to convert the folder of checkouts, run "
            f"`GIT_CEILING_DIRECTORIES={home} epc convert {folder}`\n"
        )
        before = snapshot(self.outside)
        for args, cwd in ((("home/projects",), self.outside), ((), folder)):
            with self.subTest(args=args):
                self.assertEqual(self.refused(*args, cwd=cwd), expected)
                self.assertEqual(snapshot(self.outside), before)
        self.convert(cwd=folder, env=dict(self.env, GIT_CEILING_DIRECTORIES=str(home)))
        self.assertEqual(sorted(p.name for p in (folder / "main").iterdir()), ["app", "lib"])
        self.assertTrue((home / ".git").is_dir())

    def test_epc_convert_from_a_linked_worktree_refuses_naming_its_primary_checkout(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(cwd=beside),
            f"epc convert: {beside} is a linked worktree; run `epc convert {app}`\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_submodule_and_a_separate_git_dir_clone_as_no_primary_checkout(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git(
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            self.remote(name="lib"),
            "lib",
            cwd=app,
        )
        separate = self.outside / "separate"
        run(
            "git",
            "clone",
            "-q",
            "--separate-git-dir",
            self.dir / "separate.git",
            self.remote(name="sep"),
            separate,
            cwd=self.dir,
        )
        before = snapshot(self.outside)
        for checkout in (app / "lib", separate):
            with self.subTest(checkout=checkout.name):
                self.assertEqual(
                    self.refused(cwd=checkout),
                    f"epc convert: {checkout} is no primary checkout: its .git is a file; convert a "
                    "checkout whose .git is a folder\n",
                )
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_bare_repo_without_worktrees_naming_the_flag(self) -> None:
        remote = self.remote()
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", remote, proj / ".git", cwd=self.dir)
        git("config", "extensions.worktreeConfig", "true", cwd=proj / ".git")
        git("config", "--unset", "core.bare", cwd=proj / ".git")
        git("config", "--worktree", "core.bare", "true", cwd=proj / ".git")
        feature = proj / "feature"
        git("worktree", "add", "-q", "-b", "feat/x", feature, cwd=proj / ".git")
        clone = self.outside / "clone.git"
        run("git", "clone", "-q", "--bare", remote, clone, cwd=self.dir)
        before = snapshot(self.outside)
        flag = "review the plan, then run `epc convert --worktrees`"
        for cwd, common, home in (
            (proj, proj / ".git", proj),
            (feature, proj / ".git", proj),
            (clone, clone, clone),
        ):
            with self.subTest(cwd=cwd.name):
                result = self.run_convert(cwd=cwd)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                primary = home / "main" / "app"
                self.assertIn(
                    f"epc: move the bare repo {common} to {primary / '.git'} and check out main in {primary}, "
                    "the primary checkout\n",
                    result.stdout,
                )
                self.assertIn(
                    f"{common} is a bare repo; --worktrees makes it the primary checkout {primary} as the "
                    f"plan shows; {flag}",
                    result.stderr,
                )
                self.assertEqual(snapshot(self.outside), before)
        self.checkout(self.remote(name="web"), self.outside / "web")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(cwd=self.outside),
            f"epc convert: {clone} is a bare repo; run `epc convert --worktrees {clone}`; "
            f"the repo of {proj}, {proj / '.git'}, is a bare repo; run `epc convert "
            f"--worktrees {proj}`\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def bare_project(
        self, proj: Path, *options: str, worktree_config: bool = False, git_dir: str = ".bare"
    ) -> Path:
        """options go to git clone."""
        remote = self.dir / "app.git"
        if not remote.exists():
            self.remote()
        bare = proj / git_dir
        run("git", "clone", "-q", "--bare", *options, remote, bare, cwd=self.dir)
        if worktree_config:
            git("config", "extensions.worktreeConfig", "true", cwd=bare)
            git("config", "--unset", "core.bare", cwd=bare)
            git("config", "--worktree", "core.bare", "true", cwd=bare)
        if git_dir != ".git":
            (proj / ".git").write_text(f"gitdir: ./{git_dir}\n")
        git(f"--git-dir={bare}", "worktree", "add", "-q", proj / "main", "main", cwd=proj)
        git(
            f"--git-dir={bare}", "worktree", "add", "-q", "-b", "feat/x", proj / "feature", cwd=proj
        )
        return remote

    def test_epc_convert_worktrees_folds_the_worktree_on_the_default_branch_into_the_primary_keeping_staged_unstaged_and_untracked_work(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        main = proj / "main"
        reflog = (proj / ".bare" / "worktrees" / "main" / "logs" / "HEAD").read_bytes()
        (main / "README.md").write_text("# staged\n")
        git("add", "README.md", cwd=main)
        (main / "src" / "code.txt").write_text("unstaged\n")
        (main / "untracked.txt").write_text("untracked\n")
        (main / "debug.log").write_text("ignored\n")
        status = git("status", "--porcelain", "--ignored", cwd=main)
        before = without(snapshot(main), ".git")
        out = self.convert("--worktrees", cwd=proj).stdout
        primary, feature = proj / "main" / "app", proj / "feat/x" / "app"
        self.assertIn(
            f"epc: fold the linked worktree {main} into the primary checkout {primary}, its .git the bare "
            f"repo {proj / '.bare'}\n",
            out,
        )
        self.assertIn(f"epc: remove {proj / '.git'}, which names the bare repo\n", out)
        self.assertTrue((primary / ".git").is_dir())
        self.assertEqual(without(snapshot(primary), ".git"), before)
        self.assertEqual(git("status", "--porcelain", "--ignored", cwd=primary), status)
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertEqual(git("rev-parse", "--is-bare-repository", cwd=primary), "false")
        self.assertTrue((primary / ".git" / "logs" / "HEAD").read_bytes().endswith(reflog))
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(self.listed(primary), [(primary, False), (feature, False)])
        self.assertEqual(
            sorted(p.name for p in (primary / ".git").iterdir() if "epicycle" in p.name), []
        )
        self.assertEqual(
            sorted(p.name for p in proj.iterdir()),
            sorted([".epicycle", "epicycle.json", "feat", "main", *HARNESS]),
        )

    def test_epc_convert_worktrees_builds_a_fresh_primary_where_no_worktree_holds_the_default_branch(
        self,
    ) -> None:
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", self.remote(), proj / ".git", cwd=self.dir)
        git("worktree", "add", "-q", "-b", "feat/x", proj / "feature", cwd=proj / ".git")
        out = self.convert("--worktrees", cwd=proj).stdout
        primary, feature = proj / "main" / "app", proj / "feat/x" / "app"
        self.assertIn(
            f"epc: move the bare repo {proj / '.git'} to {primary / '.git'} and check out main in {primary}, "
            "the primary checkout\n",
            out,
        )
        self.assertEqual((primary / "src" / "code.txt").read_text(), "code\n")
        self.assertEqual(git("status", "--porcelain", cwd=primary), "")
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertEqual(self.listed(primary), [(primary, False), (feature, False)])
        self.assertEqual(
            sorted(p.name for p in proj.iterdir()),
            sorted([".epicycle", "epicycle.json", "feat", "main", *HARNESS]),
        )

    def test_epc_convert_worktrees_refuses_a_missing_worktree_on_the_default_branch_and_converts_after_its_command(
        self,
    ) -> None:
        for name, lock, force in (("free", (), ""), ("held", ("--reason", "on a drive"), "-f -f ")):
            with self.subTest(name):
                proj = self.outside / name
                self.bare_project(proj)
                main = proj / "main"
                if lock:
                    git("worktree", "lock", *lock, main, cwd=proj)
                shutil.rmtree(main)
                before = snapshot(self.outside)
                refused = self.refused("--worktrees", cwd=proj)
                command = f"git --git-dir={proj / '.bare'} worktree remove {force}{main}"
                self.assertEqual(refused.count(f"the worktree {main} "), 1, refused)
                self.assertIn(f"`{command}`", refused)
                self.assertEqual(snapshot(self.outside), before)
                run(*shlex.split(command), cwd=proj)
                self.convert("--worktrees", cwd=proj)
                self.assertEqual(git("branch", "--show-current", cwd=proj / "main" / "app"), "main")

    def test_epc_convert_worktrees_refuses_a_fresh_primary_where_a_worktree_that_cannot_fold_holds_the_default_branch(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        main = proj / "main"
        git("worktree", "lock", "--reason", "on a drive", main, cwd=proj)
        before = snapshot(self.outside)
        refusal = (
            f"the worktree {main} holds the default branch main and cannot fold into the primary checkout: it is "
            f"locked (on a drive); run `git --git-dir={proj / '.bare'} worktree unlock {main}`; or run "
            f"`git -C {main} switch -c <branch>`; then convert"
        )
        self.assertEqual(self.refused("--worktrees", cwd=proj), f"epc convert: {refusal}\n")
        result = self.run_convert("--worktrees", "--dry-run", cwd=proj)
        self.assertIn(f"epc: refused: {refusal}\n", result.stdout)
        self.assertNotIn("check out main", result.stdout)
        self.assertEqual(snapshot(self.outside), before)

    def assert_folds_a_bare_project(self, proj: Path, dropped_reflog: bool) -> None:
        (proj / "main" / "work.txt").write_text("uncommitted\n")
        dropped = f"epc: drop the HEAD reflog of {proj / 'main'}, which the reftable format keeps"
        (self.assertIn if dropped_reflog else self.assertNotIn)(
            dropped, self.convert("--worktrees", "--dry-run", cwd=proj).stdout
        )
        self.convert("--worktrees", cwd=proj)
        primary = proj / "main" / "app"
        self.assertEqual((primary / "work.txt").read_text(), "uncommitted\n")
        self.assertEqual(git("status", "--porcelain", cwd=primary), "?? work.txt")
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertEqual(git("config", "--type=bool", "core.bare", cwd=primary), "false")
        self.assertEqual(self.listed(primary), [(primary, False), (proj / "feat/x" / "app", False)])

    def test_epc_convert_worktrees_folds_a_bare_repo_that_keeps_core_bare_in_its_worktree_config(
        self,
    ) -> None:
        """Git before 2.48, run in a linked worktree,
        lists such a repo's own entry without "bare"."""
        proj = self.outside / "proj"
        self.bare_project(proj, worktree_config=True)
        self.assert_folds_a_bare_project(proj, dropped_reflog=False)

    def test_epc_convert_worktrees_folds_a_bare_repo_whose_path_holds_a_space(self) -> None:
        proj = self.outside / "my proj"
        self.bare_project(proj, worktree_config=True, git_dir=".git")
        self.assert_folds_a_bare_project(proj, dropped_reflog=False)

    def test_epc_convert_worktrees_folds_a_bare_repo_at_proj_git_that_keeps_core_bare_in_its_worktree_config(
        self,
    ) -> None:
        """Git before 2.48 lists such a repo's own entry as proj, without "bare"."""
        proj = self.outside / "proj"
        self.bare_project(proj, worktree_config=True, git_dir=".git")
        self.assert_folds_a_bare_project(proj, dropped_reflog=False)

    def test_the_worktree_listing_drops_a_bare_first_entry_that_git_lists_without_its_bare_line(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj, git_dir=".git")
        listing = (
            f"worktree {proj}\0HEAD {'0' * 40}\0branch refs/heads/main\0\0"
            f"worktree {proj / 'main'}\0HEAD {'0' * 40}\0branch refs/heads/main\0\0"
            f"worktree {proj / 'feature'}\0HEAD {'0' * 40}\0branch refs/heads/feat/x\0\0"
        )
        real = subprocess.run

        def listed_without_bare(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if args[-4:] == ["worktree", "list", "--porcelain", "-z"]:
                return subprocess.CompletedProcess(args, 0, listing, "")
            return real(args, **kwargs)

        with mock.patch.object(workspace.subprocess, "run", side_effect=listed_without_bare):
            found = workspace.worktree_list(proj / "main")
        self.assertEqual(
            [(entry.path, entry.branch) for entry in found], [(proj / "feature", "feat/x")]
        )

    def test_epc_convert_worktrees_folds_a_bare_repo_under_the_reftable_format(self) -> None:
        made = run(
            "git",
            "init",
            "-q",
            "--ref-format=reftable",
            self.dir / "probe",
            cwd=self.dir,
            check=False,
        )
        if made.returncode != 0:
            self.skipTest(f"this git lacks the reftable ref format: {made.stderr.strip()}")
        proj = self.outside / "proj"
        self.bare_project(proj, "--ref-format=reftable")
        self.assert_folds_a_bare_project(proj, dropped_reflog=True)

    def test_epc_convert_worktrees_refuses_a_fold_of_a_worktree_holding_sparse_checkout_or_per_worktree_config(
        self,
    ) -> None:
        cases = {
            "config": (
                "config.worktree",
                "per-worktree config",
                ("config", "--worktree", "fixture.key", "kept"),
            ),
            "sparse": (
                "info/sparse-checkout",
                "sparse-checkout patterns",
                ("sparse-checkout", "set", "src"),
            ),
        }
        for case, (path, what, command) in cases.items():
            with self.subTest(case=case):
                proj = self.outside / case
                self.bare_project(proj, worktree_config=True)
                main = proj / "main"
                git(*command, cwd=main)
                before = snapshot(self.outside)
                held = proj / ".bare" / "worktrees" / "main" / path
                self.assertIn(
                    f"the worktree {main} holds the default branch main and cannot fold into the primary "
                    f"checkout: it holds {what} in {held}",
                    self.refused("--worktrees", cwd=proj),
                )
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_converts_a_plain_bare_clone_in_place_and_sets_its_origin_fetch_refspec(
        self,
    ) -> None:
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", self.remote(), clone, cwd=self.dir)
        self.assertEqual(
            run("git", "config", "remote.origin.fetch", cwd=clone, check=False).returncode, 1
        )
        primary = clone / "main" / "app"
        refspec = f"epc: set origin's fetch refspec {workspace.REFSPEC} in {primary}, fetch origin and set origin/HEAD\n"
        before = snapshot(self.outside)
        self.assertIn(refspec, self.convert("--worktrees", "--dry-run", cwd=clone).stdout)
        self.assertEqual(snapshot(self.outside), before)
        self.assertIn(refspec, self.convert("--worktrees", cwd=clone).stdout)
        self.assertEqual(git("config", "remote.origin.fetch", cwd=primary), workspace.REFSPEC)
        self.assertEqual(
            git("symbolic-ref", "refs/remotes/origin/HEAD", cwd=primary), "refs/remotes/origin/main"
        )
        self.assertEqual(git("status", "--porcelain", cwd=primary), "")
        self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertEqual(
            sorted(p.name for p in clone.iterdir()),
            sorted([".epicycle", "epicycle.json", "main", *HARNESS]),
        )
        other = self.outside / "lib.git"
        run("git", "clone", "-q", "--bare", self.remote(name="lib"), other, cwd=self.dir)
        self.convert(str(other), "--dir", "ws", "--worktrees", cwd=self.outside)
        lib = self.outside / "ws" / "main" / "lib"
        self.assertFalse(other.exists())
        self.assertEqual(git("status", "--porcelain", cwd=lib), "")
        self.assertEqual(
            git("rev-parse", "--verify", "-q", "origin/main", cwd=lib),
            git("rev-parse", "main", cwd=lib),
        )

    def test_epc_sync_fast_forwards_a_primary_that_convert_made_from_a_bare_clone(self) -> None:
        remote = self.remote()
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", remote, clone, cwd=self.dir)
        primary = clone / "main" / "app"
        upstream = (
            f"epc: set the upstream of main in {primary} to origin/main, unless origin lacks main\n"
        )
        self.assertIn(upstream, self.convert("--worktrees", "--dry-run", cwd=clone).stdout)
        self.assertIn(upstream, self.convert("--worktrees", cwd=clone).stdout)
        self.assertEqual(
            git("rev-parse", "--abbrev-ref", "main@{upstream}", cwd=primary), "origin/main"
        )
        source = self.dir / "app-source"
        (source / "later.txt").write_text("later\n")
        git("add", "later.txt", cwd=source)
        git("commit", "-qm", "feat: later", cwd=source)
        git("push", "-q", str(remote), "main", cwd=source)
        result = run(sys.executable, "-B", EPC, "sync", cwd=clone, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=primary), git("rev-parse", "main", cwd=source)
        )

    def test_epc_sync_fast_forwards_a_primary_that_convert_made_from_a_bare_clone_offline(
        self,
    ) -> None:
        remote = self.remote()
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", remote, clone, cwd=self.dir)
        away = self.dir / "app-away.git"
        remote.rename(away)
        result = self.convert("--worktrees", cwd=clone)
        self.assertIn("epc sync fetches origin", result.stderr)
        away.rename(remote)
        primary = clone / "main" / "app"
        self.assertEqual(git("config", "branch.main.merge", cwd=primary), "refs/heads/main")
        source = self.dir / "app-source"
        (source / "later.txt").write_text("later\n")
        git("add", "later.txt", cwd=source)
        git("commit", "-qm", "feat: later", cwd=source)
        git("push", "-q", str(remote), "main", cwd=source)
        result = run(sys.executable, "-B", EPC, "sync", cwd=clone, env=self.env, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=primary), git("rev-parse", "main", cwd=source)
        )

    def test_epc_convert_refuses_a_mirror_clone(self) -> None:
        mirror = self.outside / "app.git"
        run("git", "clone", "-q", "--mirror", self.remote(), mirror, cwd=self.dir)
        before = snapshot(self.outside)
        for flags in ((), ("--worktrees",)):
            with self.subTest(flags=flags):
                self.assertIn(
                    f"{mirror} is a mirror clone, whose fetch overwrites its local branches; clone a checkout "
                    "of its origin, then convert that",
                    self.refused(*flags, cwd=mirror),
                )
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_bare_repo_fetching_origin_into_its_local_branches(
        self,
    ) -> None:
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", self.remote(), clone, cwd=self.dir)
        git("config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*", cwd=clone)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--worktrees", cwd=clone),
            f"epc convert: {clone} fetches origin into its local branches (+refs/heads/*:refs/heads/*), "
            f"so a fetch overwrites the local branches; run `git --git-dir={clone} "
            f"config --replace-all remote.origin.fetch '{workspace.REFSPEC}'`; then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_an_origin_fetch_refspec_of_refs_into_refs(self) -> None:
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", self.remote(), clone, cwd=self.dir)
        git("config", "remote.origin.fetch", "+refs/*:refs/*", cwd=clone)
        before = snapshot(self.outside)
        for flags in ((), ("--worktrees",)):
            with self.subTest(flags=flags):
                self.assertIn(
                    f"{clone} fetches origin into its local branches (+refs/*:refs/*), so a fetch overwrites "
                    "the local branches",
                    self.refused(*flags, cwd=clone),
                )
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_converts_a_plain_bare_clone_in_place_with_a_linked_worktree(
        self,
    ) -> None:
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", self.remote(), clone, cwd=self.dir)
        tree = self.outside / "wt"
        git("worktree", "add", "-q", "-b", "feat/y", tree, cwd=clone)
        (tree / "local.txt").write_text("local\n")
        git("add", "local.txt", cwd=tree)
        git("commit", "-qm", "feat: local", cwd=tree)
        (tree / "wip.txt").write_text("wip\n")
        self.convert("--worktrees", str(clone), cwd=self.outside)
        primary, moved = clone / "main" / "app", clone / "feat/y" / "app"
        self.assertFalse(tree.exists())
        self.assertEqual((moved / "local.txt").read_text(), "local\n")
        self.assertEqual(git("status", "--porcelain", cwd=moved), "?? wip.txt")
        self.assertEqual(git("branch", "--show-current", cwd=moved), "feat/y")
        self.assertEqual(git("status", "--porcelain", cwd=primary), "")
        self.assertEqual(self.listed(primary), [(primary, False), (moved, False)])
        self.assertEqual(
            sorted(p.name for p in clone.iterdir()),
            sorted([".epicycle", "epicycle.json", "feat", "main", *HARNESS]),
        )

    def test_epc_convert_worktrees_folds_a_worktree_into_a_primary_place_inside_a_moving_worktree(
        self,
    ) -> None:
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", self.remote(), proj / ".bare", cwd=self.dir)
        git("branch", "-m", "main", "trunk", cwd=proj / ".bare")
        (proj / ".git").write_text("gitdir: ./.bare\n")
        trunk, held = proj / "trunk", proj / "main"
        git("worktree", "add", "-q", trunk, "trunk", cwd=proj)
        git("worktree", "add", "-q", "-b", "foo", held, cwd=proj)
        (trunk / "t.txt").write_text("trunk\n")
        (held / "w.txt").write_text("foo\n")
        out = self.convert("--worktrees", cwd=proj).stdout
        primary, moved = proj / "main" / "app", proj / "foo" / "app"
        self.assertIn(
            f"epc: fold the linked worktree {trunk} into the primary checkout {primary}", out
        )
        self.assertEqual(git("status", "--porcelain", cwd=primary), "?? t.txt")
        self.assertEqual(git("branch", "--show-current", cwd=primary), "trunk")
        self.assertEqual(git("status", "--porcelain", cwd=moved), "?? w.txt")
        self.assertEqual(sorted(p.name for p in (proj / "main").iterdir()), ["app"])
        self.assertEqual(self.listed(primary), [(primary, False), (moved, False)])

    def test_epc_convert_worktrees_refuses_a_fold_of_a_worktree_inside_another_repos_moving_checkout(
        self,
    ) -> None:
        app = self.checkout(self.remote(name="lib"), self.outside / "a")
        proj = self.outside / "bproj"
        run("git", "clone", "-q", "--bare", self.remote(), proj / ".bare", cwd=self.dir)
        (proj / ".git").write_text("gitdir: ./.bare\n")
        fold = app / "bmain"
        git("worktree", "add", "-q", fold, "main", cwd=proj)
        before = snapshot(self.outside)
        self.assertIn(
            f"the worktree {fold}, which folds into {self.outside / 'main' / 'app'}, sits in the checkout "
            f"{app}, which moves; move one by hand, then run `epc convert a bproj --worktrees`",
            self.refused("a", "bproj", "--worktrees", cwd=self.outside),
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_folds_a_worktree_holding_auto_merge_and_refuses_one_holding_a_commit_message(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        main, admin = proj / "main", proj / ".bare" / "worktrees" / "main"
        (admin / "SQUASH_MSG").write_text("squashed\n")
        before = snapshot(self.outside)
        self.assertIn(
            f"it holds {admin / 'SQUASH_MSG'}, which the fold cannot carry; run `git -C "
            f"{main} commit`, or delete {admin / 'SQUASH_MSG'}",
            self.refused("--worktrees", cwd=proj),
        )
        self.assertEqual(snapshot(self.outside), before)
        (admin / "SQUASH_MSG").unlink()
        git("update-ref", "AUTO_MERGE", "HEAD^{tree}", cwd=main)
        self.assertTrue((admin / "AUTO_MERGE").is_file())
        self.convert("--worktrees", cwd=proj)
        self.assertEqual(git("status", "--porcelain", cwd=main / "app"), "")

    def test_an_interrupted_convert_names_that_it_moved_none(self) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        root, moves, refusals = workspace.in_place(proj)
        plan = workspace.Plan(root, None, moves, refusals, worktrees=True)
        with (
            mock.patch.object(
                workspace, "resolved_pin", return_value=("v0.9.0", COMMITS["v0.9.0"])
            ),
            mock.patch.object(workspace, "stage_version", return_value=None),
            mock.patch.object(workspace, "place", side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(workspace.Failure) as raised:
                plan.run(None)
        self.assertEqual(str(raised.exception), "interrupted; moved none")

    def test_a_signal_held_to_the_end_of_converts_moves_stops_the_run_naming_the_rerun_and_the_setups_to_run(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        self.worktree(app, "feat/x", self.outside / "app-x")
        root, moves, refusals = workspace.in_place(app)
        plan = workspace.Plan(root, None, moves, refusals, worktrees=True)
        place, handler = workspace.place, signal.getsignal(signal.SIGTERM)

        def signalled(
            moves: list[workspace.Move],
            strays: list[workspace.Worktree],
            linked: dict[str, list[workspace.Worktree]],
        ) -> None:
            place(moves, strays, linked)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(
                workspace, "resolved_pin", return_value=("v0.9.0", COMMITS["v0.9.0"])
            ),
            mock.patch.object(workspace, "stage_version", return_value=None),
            mock.patch.object(workspace, "place", side_effect=signalled),
        ):
            with self.assertRaises(workspace.Failure) as raised:
                plan.run(None)
        self.assertEqual(
            str(raised.exception),
            "interrupted after the moves; the config, the setups and the peers stay undone: run "
            f"`epc convert {app}`, then `epc sync`, which fills the peers; run the setup of each worktree "
            f"it moved by hand: {app / 'feat/x' / 'app'}",
        )
        self.assertEqual(git("branch", "--show-current", cwd=app / "feat/x" / "app"), "feat/x")
        self.assertTrue((app / "main" / "app" / ".git").is_dir())
        self.assertFalse((app / "epicycle.json").exists())
        self.assertEqual(signal.getsignal(signal.SIGTERM), handler)

    def test_a_signal_held_to_the_end_of_converts_moves_names_the_setup_a_primary_made_from_a_bare_clone_needs(
        self,
    ) -> None:
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", self.remote(), clone, cwd=self.dir)
        root, moves, refusals = workspace.in_place(clone)
        plan = workspace.Plan(root, None, moves, refusals, worktrees=True)
        place = workspace.place

        def signalled(
            moves: list[workspace.Move],
            strays: list[workspace.Worktree],
            linked: dict[str, list[workspace.Worktree]],
        ) -> None:
            place(moves, strays, linked)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(
                workspace, "resolved_pin", return_value=("v0.9.0", COMMITS["v0.9.0"])
            ),
            mock.patch.object(workspace, "stage_version", return_value=None),
            mock.patch.object(workspace, "place", side_effect=signalled),
        ):
            with self.assertRaises(workspace.Failure) as raised:
                plan.run(None)
        primary = clone / "main" / "app"
        self.assertEqual(
            str(raised.exception),
            "interrupted after the moves; the config, the setups and the peers stay undone: run "
            f"`epc convert {clone}`, then `epc sync`, which fills the peers; set up each "
            f"primary made from a bare repo: run `git -C {primary} config remote.origin.fetch "
            f"'{workspace.REFSPEC}'`, then `git -C {primary} fetch origin`, then `git -C {primary} remote "
            f"set-head origin -a`, then `git -C {primary} config branch.main.remote origin`, then "
            f"`git -C {primary} config branch.main.merge refs/heads/main`",
        )
        self.assertEqual(
            run("git", "config", "remote.origin.fetch", cwd=primary, check=False).returncode, 1
        )

    def test_epc_convert_worktrees_refuses_a_fold_of_a_worktree_mid_cherry_pick_sequence(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        main, feature = proj / "main", proj / "feature"
        for n in "123":
            (feature / "src" / "code.txt").write_text(f"pick {n}\n")
            git("commit", "-qam", f"feat: pick {n}", cwd=feature)
        (main / "src" / "code.txt").write_text("main\n")
        git("commit", "-qam", "feat: main", cwd=main)
        self.assertNotEqual(
            run(
                "git", "cherry-pick", "feat/x~2", "feat/x~1", "feat/x", cwd=main, check=False
            ).returncode,
            0,
        )
        (main / "src" / "code.txt").write_text("resolved\n")
        git("add", "src/code.txt", cwd=main)
        git("-c", "core.editor=true", "commit", "-q", "--no-edit", cwd=main)
        sequencer = proj / ".bare" / "worktrees" / "main" / "sequencer"
        self.assertTrue(sequencer.is_dir())
        before = snapshot(self.outside)
        self.assertIn(
            f"the worktree {main} holds the default branch main and cannot fold into the primary checkout: it "
            f"holds {sequencer}, which the fold cannot carry; run `git -C {main} cherry-pick "
            f"--continue`, or `git -C {main} cherry-pick --quit`",
            self.refused("--worktrees", cwd=proj),
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_fold_of_a_worktree_with_a_split_index_naming_its_fix(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        main = proj / "main"
        git("update-index", "--split-index", cwd=main)
        before = unstamped_files(snapshot(self.outside))  # git freshens a shared index it reads
        self.assertIn(
            f"the worktree {main} holds the default branch main and cannot fold into the primary checkout: it "
            f"holds a split index; run `git -C {main} update-index --no-split-index`",
            self.refused("--worktrees", cwd=proj),
        )
        self.assertEqual(unstamped_files(snapshot(self.outside)), before)
        git("update-index", "--no-split-index", cwd=main)
        self.convert("--worktrees", cwd=proj)
        self.assertEqual(git("status", "--porcelain", cwd=main / "app"), "")

    def test_epc_convert_worktrees_converts_a_bare_repo_under_safe_barerepository_explicit(
        self,
    ) -> None:
        count = int(ENV.get("GIT_CONFIG_COUNT", "0"))
        explicit = dict(
            self.env,
            GIT_CONFIG_COUNT=str(count + 1),
            **{
                f"GIT_CONFIG_KEY_{count}": "safe.bareRepository",
                f"GIT_CONFIG_VALUE_{count}": "explicit",
            },
        )
        proj = self.outside / "proj"
        self.bare_project(proj)
        clone = self.outside / "app.git"
        run("git", "clone", "-q", "--bare", self.dir / "app.git", clone, cwd=self.dir)
        self.convert("--worktrees", cwd=proj / "feature", env=explicit)
        self.convert("--worktrees", cwd=clone, env=explicit)
        for primary in (proj / "main" / "app", clone / "main" / "app"):
            with self.subTest(primary=primary):
                self.assertEqual(git("status", "--porcelain", cwd=primary), "")
                self.assertEqual(git("branch", "--show-current", cwd=primary), "main")
        self.assertEqual(
            self.config(proj)["repos"], {"app": {"remotes": {"origin": str(self.dir / "app.git")}}}
        )

    def test_epc_convert_worktrees_pins_a_fresh_primary_at_the_release_its_default_branch_pins(
        self,
    ) -> None:
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", self.pinned(), proj / ".git", cwd=self.dir)
        out = self.convert("--worktrees", "--dry-run", cwd=proj).stdout
        self.assertIn("epc: pin the workspace at v0.9.0\n", out)
        self.convert("--worktrees", cwd=proj)
        self.assertEqual(
            {k: v for k, v in self.config(proj).items() if k != "repos"},
            {"version": "v0.9.0", "commit": COMMITS["v0.9.0"]},
        )
        self.assertEqual(self.log.read_text(), f"setup {proj / 'main' / 'app'}\n")

    def test_epc_convert_worktrees_refuses_a_hook_of_a_bare_repos_own_before_anything_moves(
        self,
    ) -> None:
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", self.pinned(), proj / ".git", cwd=self.dir)
        own = proj / ".git" / "hooks" / "pre-commit"
        own.write_text("#!/bin/sh\nexit 0\n")
        own.chmod(0o755)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--worktrees", cwd=proj),
            f"epc convert: {own} is a hook of the repo's own; move it aside, then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_builds_a_fresh_primary_where_a_worktree_moving_out_held_its_place(
        self,
    ) -> None:
        proj = self.outside / "proj"
        run("git", "clone", "-q", "--bare", self.remote(), proj / ".bare", cwd=self.dir)
        (proj / ".git").write_text("gitdir: ./.bare\n")
        held = proj / "main"
        git("worktree", "add", "-q", "-b", "feat/x", held, cwd=proj)
        (held / "wip.txt").write_text("wip\n")
        self.convert("--worktrees", cwd=proj)
        primary, moved = proj / "main" / "app", proj / "feat/x" / "app"
        self.assertEqual((moved / "wip.txt").read_text(), "wip\n")
        self.assertEqual(git("branch", "--show-current", cwd=moved), "feat/x")
        self.assertEqual(git("status", "--porcelain", cwd=primary), "")
        self.assertEqual(sorted(p.name for p in (proj / "main").iterdir()), ["app"])
        self.assertEqual(self.listed(primary), [(primary, False), (moved, False)])

    def test_epc_convert_worktrees_refuses_a_bare_repo_where_a_name_it_parks_a_path_at_exists(
        self,
    ) -> None:
        proj = self.outside / "proj"
        self.bare_project(proj)
        parked = proj / ".bare" / ".index.epicycle-move"
        parked.write_text("held\n")
        before = snapshot(self.outside)
        self.assertIn(
            f"{parked} exists; move it aside, then convert", self.refused("--worktrees", cwd=proj)
        )
        self.assertEqual(snapshot(self.outside), before)

    def rolls_back(
        self, stops: list[tuple[FunctionType, type[BaseException]]], once: int | None = None
    ) -> None:
        """stops are (stop, the exception place raises) pairs.
        Each stops a fold and a fresh bare repo after every call place makes;
        once stops only the fold, after that call."""

        def fold(proj: Path) -> list[Path]:
            self.bare_project(proj)
            (proj / "main" / "README.md").write_text("# staged\n")
            git("add", "README.md", cwd=proj / "main")
            (proj / "main" / "untracked.txt").write_text("untracked\n")
            return [proj / "main", proj / "feature"]

        def fresh(proj: Path) -> list[Path]:
            remote = self.dir / "app.git"
            run(
                "git",
                "clone",
                "-q",
                "--bare",
                remote if remote.exists() else self.remote(),
                proj / ".git",
                cwd=self.dir,
            )
            git("worktree", "add", "-q", "-b", "feat/x", proj / "feature", cwd=proj / ".git")
            return [proj / "feature"]

        def state(
            proj: Path, trees: list[Path]
        ) -> tuple[object, list[str], list[tuple[Path, bool]]]:
            """The indexes are left out: git status refreshes them."""
            tree = {
                path: (content, mode)
                for path, (content, mode, _) in snapshot(proj).items()
                if not path.endswith("/index")
            }
            return tree, [git("status", "--porcelain", cwd=t) for t in trees], self.listed(trees[0])

        for build in (fold, fresh) if once is None else (fold,):
            for stop, raised in stops:
                # Each round that stops leaves proj as it was, for the next round;
                # the last round converts the project.
                proj = self.outside / f"{build.__name__}-{stop.__name__}"
                trees = build(proj)
                before = state(proj, trees)
                at = 0 if once is None else once - 1
                while True:
                    at += 1
                    root, moves, refusals = workspace.in_place(proj)
                    plan = workspace.Plan(root, None, moves, refusals, worktrees=True)
                    self.assertEqual(plan.refusals, [])
                    stand_ins = stop([], at)
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(
                            mock.patch.object(workspace.os, "rename", stand_ins["rename"])
                        )
                        if "git" in stand_ins:
                            stack.enter_context(
                                mock.patch.object(workspace, "git", stand_ins["git"])
                            )
                        if "run" in stand_ins:
                            stack.enter_context(
                                mock.patch.object(workspace.subprocess, "run", stand_ins["run"])
                            )
                        try:
                            workspace.place(plan.moves, plan.strays, plan.linked)
                        except raised as error:
                            if raised is workspace.Failure:
                                self.assertTrue(
                                    str(error).startswith(
                                        "cannot move the checkouts, and moved none: "
                                    ),
                                    error,
                                )
                        else:
                            self.assertIsNone(once, f"place ran to its end, past call {at}")
                            break
                    self.assertEqual(
                        state(proj, trees), before, f"{build.__name__}, {stop.__name__} at {at}"
                    )
                    if once is not None:
                        break
                if once is None:
                    self.assertGreater(at, 5)

    def stopping(self, act: FunctionType) -> FunctionType:
        rename, call_run = os.rename, subprocess.run

        def stop(calls: list[tuple[object, ...]], at: int) -> dict[str, Callable[..., object]]:
            def wrap(real: Callable[..., object]) -> Callable[..., object]:
                def call(*args: object, **kwargs: object) -> object:
                    calls.append(args)
                    out = real(*args, **kwargs)
                    if len(calls) == at:
                        act()
                    return out

                return call

            return {"rename": wrap(rename), "run": wrap(call_run)}

        stop.__name__ = act.__name__
        return stop

    def test_a_failed_fold_leaves_the_bare_repo_and_its_worktrees_as_they_were(self) -> None:
        rename, call_git = os.rename, workspace.git

        def failing(calls: list[tuple[object, ...]], at: int) -> dict[str, Callable[..., object]]:
            def call(*args: Any, **kwargs: Any) -> object:
                calls.append(args)
                if len(calls) == at:
                    raise OSError(28, "No space left on device")
                return (rename if len(args) == 2 and not kwargs else call_git)(*args, **kwargs)

            return {"rename": call, "git": call}

        def interrupted() -> NoReturn:
            raise KeyboardInterrupt

        self.rolls_back(
            [(failing, workspace.Failure), (self.stopping(interrupted), KeyboardInterrupt)]
        )

    def test_a_sigterm_during_a_fold_leaves_the_bare_repo_and_its_worktrees_as_they_were(
        self,
    ) -> None:
        def terminated() -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        self.rolls_back([(self.stopping(terminated), KeyboardInterrupt)], once=5)

    def test_epc_convert_of_several_checkouts_in_one_folder_makes_it_a_workspace_holding_them_and_leaves_its_other_checkouts_in_place(
        self,
    ) -> None:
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
        self.assertEqual(
            self.config(folder)["repos"],
            {
                "app": {"remotes": {"origin": str(app_remote)}},
                "tools": {"remotes": {"origin": str(lib_remote)}},
            },
        )
        self.assertEqual(snapshot(other), before)
        self.assertEqual(
            sorted(self.log.read_text().splitlines()),
            [f"setup {folder / 'main' / 'app'}", f"setup {folder / 'main' / 'tools'}"],
        )

    def test_epc_convert_dir_at_an_existing_workspace_adds_the_checkouts_to_it(self) -> None:
        ws = self.checkout(self.pinned(), self.outside / "ws")
        self.convert(cwd=ws)
        lib_remote = self.pinned(name="lib")
        lib = self.checkout(lib_remote, self.outside / "elsewhere" / "lib")
        (lib / "work.txt").write_text("uncommitted\n")
        out = self.convert(str(lib), "--dir", "ws", cwd=self.outside).stdout
        self.assertIn(f"epc: the checkouts join the workspace {ws}\n", out)
        self.assertFalse(lib.exists())
        self.assertEqual((ws / "main" / "lib" / "work.txt").read_text(), "uncommitted\n")
        self.assertEqual(
            self.config(ws),
            {
                "repos": {
                    "app": {"remotes": {"origin": str(self.dir / "app.git")}},
                    "lib": {"remotes": {"origin": str(lib_remote)}},
                },
                "version": "v0.9.0",
                "commit": COMMITS["v0.9.0"],
            },
        )
        self.assertIn(f"setup {ws / 'main' / 'lib'}", self.log.read_text().splitlines())
        before = snapshot(self.outside)
        self.convert("ws/main/lib", "--dir", "ws", cwd=self.outside)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_prints_each_move_each_refusal_with_its_fix_and_the_by_hand_updates_and_changes_no_file(
        self,
    ) -> None:
        folder = self.outside / "project"
        app = self.checkout(self.pinned(), folder / "app")
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        beside = self.outside / "lib-feature"
        git(
            "worktree",
            "add",
            "-q",
            "--lock",
            "--reason",
            "on a drive",
            "-b",
            "feat/beside",
            beside,
            cwd=lib,
        )
        before = snapshot(self.outside)
        result = self.run_convert("app", "lib", "--worktrees", "--dry-run", cwd=folder)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        out = result.stdout
        self.assertIn(f"epc: {folder} becomes the workspace\n", out)
        self.assertIn(f"epc: move {app} to {folder / 'main' / 'app'}\n", out)
        self.assertIn(f"epc: move {lib} to {folder / 'main' / 'lib'}\n", out)
        self.assertIn("epc: pin the workspace at v0.9.0\n", out)
        self.assertIn(
            f"epc: refused: the worktree {beside} is locked (on a drive); run "
            f"`git -C {lib} worktree unlock {beside}`; then convert\n",
            out,
        )
        self.assertIn(
            "epc: update paths to the old checkouts in scripts, aliases and editor settings\n", out
        )
        self.assertNotIn("open sessions", out)
        self.assertEqual(
            result.stderr,
            "epc convert: the dry run changed nothing; 1 refused, each named above with its fix\n",
        )
        self.assertEqual(snapshot(self.outside), before)
        git("worktree", "unlock", beside, cwd=lib)
        before = snapshot(self.outside)
        out = self.convert(
            "--dry-run", cwd=app, env=dict(self.env, EPICYCLE_REMOTE=str(self.dir / "absent.git"))
        ).stdout
        self.assertIn(f"epc: move {app} to {app / 'main' / 'app'}\n", out)
        self.assertTrue(out.endswith("epc: a dry run: changed nothing\n"), out)
        self.assertEqual(snapshot(self.outside), before)
        self.assertFalse((self.dir / "cache").exists())

    def test_epc_convert_of_several_checkouts_one_of_them_main_moves_main_into_place_first(
        self,
    ) -> None:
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

    def test_epc_convert_of_several_checkouts_refuses_a_main_it_leaves_in_place_before_anything_moves(
        self,
    ) -> None:
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        main = self.checkout(self.remote(name="core"), folder / "main")
        before = snapshot(self.outside)
        refusal = (
            f"{main} exists, where the workspace holds its primary checkouts; move it aside, or run "
            f"`epc convert <path>... {main}`"
        )
        result = self.run_convert("app", "lib", "--dry-run", cwd=folder)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"epc: refused: {refusal}\n", result.stdout)
        self.assertEqual(self.refused("app", "lib", cwd=folder), f"epc convert: {refusal}\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_names_every_refusal_of_checkouts_it_cannot_place(self) -> None:
        lib = self.checkout(self.remote(name="lib"), self.outside / "two" / "lib")
        app = self.checkout(self.remote(name="web"), self.outside / "three" / "web")
        missing = self.outside / "absent"
        before = snapshot(self.outside)
        result = self.run_convert(str(lib), str(app), str(missing), "--dry-run", cwd=self.outside)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("epc: the workspace's folder is unknown\n", result.stdout)
        self.assertIn(
            f"epc: refused: {missing} is no git checkout; name a checkout's folder\n", result.stdout
        )
        self.assertIn(
            f"epc: refused: the checkouts sit in {self.outside / 'three'}, {self.outside / 'two'}; name the "
            "workspace's folder: --dir <dir>\n",
            result.stdout,
        )
        self.assertEqual(
            result.stderr,
            "epc convert: the dry run changed nothing; 2 refused, each named above with its fix\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_of_a_checkout_without_an_origin_names_that_refusal_alone(
        self,
    ) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        result = self.run_convert("--dry-run", cwd=app)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            f"epc: refused: {app} has no origin; run `git -C {app} remote add origin <url>`\n",
            result.stdout,
        )
        self.assertNotIn("holds no repos", result.stdout)
        self.assertEqual(
            result.stderr,
            "epc convert: the dry run changed nothing; 1 refused, each named above with its fix\n",
        )

    def test_epc_convert_of_several_checkouts_takes_a_plain_main_folder_and_refuses_a_main_file(
        self,
    ) -> None:
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        (folder / "main").write_text("a file\n")
        self.assertEqual(
            self.refused("app", "lib", cwd=folder),
            f"epc convert: {folder / 'main'} exists, where the workspace holds its primary checkouts; "
            "move it aside, then convert\n",
        )
        (folder / "main").unlink()
        (folder / "main").mkdir()
        self.convert("app", "lib", cwd=folder)
        self.assertEqual(sorted(p.name for p in (folder / "main").iterdir()), ["app", "lib"])

    def test_a_failed_move_of_several_checkouts_puts_every_checkout_back(self) -> None:
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "app")
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        before = snapshot(self.outside)
        rename = os.rename
        calls = []

        def failing(source: Path, target: Path) -> None:
            calls.append(target)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            rename(source, target)

        moves = [
            workspace.Move("app", app, folder / "main" / "app"),
            workspace.Move("lib", lib, folder / "main" / "lib"),
        ]
        with mock.patch.object(workspace.os, "rename", failing):
            with self.assertRaises(workspace.Failure) as raised:
                workspace.move_checkouts(moves)
        self.assertEqual(
            str(raised.exception),
            "cannot move the checkouts, and moved none: [Errno 28] No space left on device",
        )
        self.assertEqual(unstamped(snapshot(self.outside), "project"), unstamped(before, "project"))

    def test_a_move_interrupted_between_its_two_renames_puts_the_checkout_back(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        before = snapshot(self.outside)
        rename = os.rename
        calls = []

        def interrupted(source: Path, target: Path) -> None:
            calls.append(target)
            if len(calls) == 2:
                raise KeyboardInterrupt
            rename(source, target)

        with mock.patch.object(workspace.os, "rename", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                workspace.move_checkouts([workspace.Move("app", app, app / "main" / "app")])
        self.assertEqual(snapshot(self.outside), before)

    def test_a_rollback_names_a_rename_whose_source_a_folder_took_again_as_left_moved(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        moved = self.outside / "moved"
        journal = workspace.Journal()
        journal.rename(app, moved)
        app.mkdir()
        (app / "new.txt").write_text("new\n")
        self.assertEqual(journal.rollback(), [f"{app} sits at {moved}"])
        self.assertTrue((moved / ".git").is_dir())

    def test_a_move_that_cannot_move_back_names_the_checkout_left_moved(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        rename = os.rename
        calls = []

        def failing(source: Path, target: Path) -> None:
            calls.append(target)
            if len(calls) >= 2:
                raise OSError(28, "No space left on device")
            rename(source, target)

        parked = self.outside / ".app.epicycle-move"
        with mock.patch.object(workspace.os, "rename", failing):
            with self.assertRaises(workspace.Failure) as raised:
                workspace.move_checkouts([workspace.Move("app", app, app / "main" / "app")])
        self.assertEqual(
            str(raised.exception),
            "cannot move the checkouts ([Errno 28] No space left on device), "
            f"and these stay moved: {app} sits at {parked}",
        )
        self.assertTrue((parked / ".git").is_dir())

    def test_epc_convert_refuses_a_checkout_in_the_middle_of_a_rebase(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git("switch", "-q", "-c", "topic", cwd=app)
        (app / "README.md").write_text("# topic\n")
        git("commit", "-qam", "feat: topic", cwd=app)
        git("switch", "-q", "main", cwd=app)
        (app / "README.md").write_text("# main\n")
        git("commit", "-qam", "feat: main", cwd=app)
        self.assertEqual(run("git", "rebase", "-q", "topic", cwd=app, check=False).returncode, 1)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(cwd=app),
            f"epc convert: {app} is in the middle of a rebase; finish or abort the rebase, then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_worktree_holding_submodules_whose_way_to_its_git_dir_the_move_changes(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        submodules = ("-c", "protocol.file.allow=always")
        git(*submodules, "submodule", "add", "-q", self.remote(name="sub"), "sub", cwd=app)
        git("commit", "-qm", "feat: sub", cwd=app)
        beside, inside = self.outside / "app-feature", app / "trees" / "inner"
        for worktree, branch in ((beside, "feat/beside"), (inside, "feat/inner")):
            git("worktree", "add", "-q", "-b", branch, worktree, cwd=app)
            git(*submodules, "submodule", "update", "-q", "--init", cwd=worktree)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--worktrees", cwd=app),
            "epc convert: "
            + "; ".join(
                f"the worktree {worktree} holds submodules, which lose their git dirs in the move; run "
                f"`git -C {worktree} submodule deinit --all`, then convert"
                for worktree in (beside, inside)
            )
            + "\n",
        )
        self.assertEqual(snapshot(self.outside), before)
        for worktree in (beside, inside):
            git("submodule", "deinit", "-q", "--all", cwd=worktree)
        self.convert("--worktrees", cwd=app)
        self.assertEqual(git("status", "--porcelain", cwd=app / "feat/inner" / "app"), "")

    def test_epc_convert_names_each_relative_remote_url_with_the_path_it_named_before_the_move(
        self,
    ) -> None:
        remote, upstream = self.remote(), self.remote(name="upstream")
        app = self.checkout(remote, self.outside / "app")
        relative = os.path.relpath(upstream, app)
        git("remote", "add", "upstream", relative, cwd=app)
        git("remote", "add", "mirror", "host.invalid:app.git", cwd=app)
        out = self.convert(cwd=app).stdout
        fix = f"`git -C {app / 'main' / 'app'} remote set-url upstream {upstream}`"
        self.assertIn(
            f"epc: the remote upstream of app names {relative}, relative to {app}; run {fix}\n", out
        )
        self.assertNotIn("the remote origin", out)
        self.assertNotIn("the remote mirror", out)
        self.assertEqual(self.config(app)["repos"]["app"]["remotes"]["upstream"], relative)
        run("sh", "-c", fix, cwd=self.dir)
        git("fetch", "-q", "upstream", cwd=app / "main" / "app")

    def test_epc_convert_records_each_remote_of_the_checkout(self) -> None:
        remote, upstream = self.remote(), self.remote(name="upstream")
        app = self.checkout(remote, self.outside / "app")
        git("remote", "add", "upstream", upstream, cwd=app)
        git("remote", "add", "mirror", "https://example.invalid/app.git", cwd=app)
        self.convert(cwd=app)
        self.assertEqual(
            self.config(app)["repos"],
            {
                "app": {
                    "remotes": {
                        "origin": str(remote),
                        "mirror": "https://example.invalid/app.git",
                        "upstream": str(upstream),
                    }
                }
            },
        )

    def test_epc_convert_refuses_two_checkouts_with_one_origin_before_anything_moves(self) -> None:
        folder = self.outside / "project"
        remote = self.remote()
        self.checkout(remote, folder / "app")
        self.checkout(remote, folder / "copy")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("project", cwd=self.outside),
            f"epc convert: repos app and copy share the origin {remote}\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_of_the_kits_own_checkout_pins_the_workspace_to_main_and_fetches_nothing(
        self,
    ) -> None:
        remote = self.remote({"check": "true"}, name="kit", files={"bin/epc": STUB})
        kit = self.checkout(remote, self.outside / "kit")
        self.env.update(
            EPICYCLE_REMOTE=str(self.dir / "absent.git"),
            EPICYCLE_ARCHIVE=f"file://{self.dir}/absent/{{commit}}.tar.gz",
        )
        self.convert(cwd=kit)
        self.assertEqual(
            {k: v for k, v in self.config(kit).items() if k != "repos"}, {"version": "main"}
        )
        self.assertTrue((kit / "main" / "kit" / "bin" / "epc").is_file())
        self.assertFalse((kit / ".epicycle").exists())
        # The cache holds the harness's lock folder only: no release fetched.
        self.assertEqual(sorted(entry.name for entry in (self.dir / "cache").iterdir()), ["lock"])

    def test_epc_convert_of_a_repo_holding_epicycle_json_writes_the_shims_and_unsets_its_core_hookspath(
        self,
    ) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        git("config", "--local", "core.hooksPath", ".githooks", cwd=app)
        out = self.convert(cwd=app).stdout
        main = app / "main" / "app"
        self.assertIn("unset core.hooksPath, which held .githooks\n", out)
        self.assertEqual(
            run("git", "config", "--local", "core.hooksPath", cwd=main, check=False).stdout, ""
        )
        hooks_dir = self.hooks_dir(main)
        for name in hooks.NAMES:
            with self.subTest(hook=name):
                self.assertEqual((hooks_dir / name).read_text(), hooks.shim(name))
                self.assertTrue(os.access(hooks_dir / name, os.X_OK))

    def test_epc_convert_builds_a_workspace_from_a_repo_holding_no_epicycle_json_and_leaves_its_git_hooks_alone(
        self,
    ) -> None:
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
        self.assertEqual(
            sorted(p.name for p in (main / ".git" / "hooks").iterdir()), ["pre-commit"]
        )
        self.assertEqual((main / ".git" / "hooks" / "pre-commit").read_text(), own)
        self.assertEqual(
            {k: v for k, v in self.config(app).items() if k != "repos"},
            {"version": "v0.10.0", "commit": COMMITS["v0.10.0"]},
        )

    def test_epc_convert_refuses_a_hook_of_the_repos_own_before_anything_moves(self) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        own = app / ".git" / "hooks" / "pre-commit"
        own.write_text("#!/bin/sh\necho own\n")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused(cwd=app),
            f"epc convert: {own} is a hook of the repo's own; move it aside, then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def worktree(self, primary: Path, branch: str, path: Path, *options: str) -> Path:
        git("worktree", "add", "-q", *options, "-b", branch, path, cwd=primary)
        return path

    def listed(self, primary: Path) -> list[tuple[Path, bool]]:
        """(path, prunable) of each worktree git lists in the repo of primary."""
        out = []
        for block in git("worktree", "list", "--porcelain", cwd=primary).split("\n\n"):
            lines = block.splitlines()
            out.append(
                (
                    Path(lines[0][len("worktree ") :]),
                    any(line.startswith("prunable") for line in lines),
                )
            )
        return out

    def test_epc_convert_without_worktrees_refuses_a_checkout_with_a_linked_worktree_outside_the_layout_printing_the_plan_and_naming_worktrees(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.worktree(app, "feat/beside", self.outside / "app-feature")
        before = snapshot(self.outside)
        result = self.run_convert(cwd=app)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"epc: move {app} to {app / 'main' / 'app'}\n", result.stdout)
        self.assertIn(
            f"epc: move the linked worktree {beside} to {app / 'feat/beside' / 'app'}\n",
            result.stdout,
        )
        self.assertEqual(
            result.stderr,
            f"epc convert: the linked worktrees {beside} sit outside the layout; --worktrees "
            "moves them as the plan shows; review the plan, then run `epc convert "
            "--worktrees`\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_moves_a_sibling_worktree_to_its_branch_folder_keeping_uncommitted_and_ignored_files(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.worktree(app, "feat/beside", self.outside / "app-feature")
        (beside / "README.md").write_text("# staged\n")
        git("add", "README.md", cwd=beside)
        (beside / "src" / "code.txt").write_text("unstaged\n")
        (beside / "untracked.txt").write_text("untracked\n")
        (beside / "debug.log").write_text("ignored\n")
        status = git("status", "--porcelain", "--ignored", cwd=beside)
        before = without(snapshot(beside), ".git")
        out = self.convert("--worktrees", cwd=app).stdout
        moved, main = app / "feat/beside" / "app", app / "main" / "app"
        self.assertIn(f"epc: move the linked worktree {beside} to {moved}\n", out)
        self.assertFalse(beside.exists())
        self.assertEqual(without(snapshot(moved), ".git"), before)
        self.assertEqual(git("status", "--porcelain", "--ignored", cwd=moved), status)
        self.assertEqual(git("branch", "--show-current", cwd=moved), "feat/beside")
        self.assertEqual(
            Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=moved)),
            main / ".git",
        )
        self.assertEqual(self.listed(main), [(main, False), (moved, False)])

    def test_epc_convert_worktrees_moves_a_worktree_inside_the_primarys_tree_to_its_branch_folder(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        inside = self.worktree(app, "feat/inner", app / ".worktrees" / "inner")
        (inside / "work.txt").write_text("uncommitted\n")
        self.convert("--worktrees", cwd=app)
        moved, main = app / "feat/inner" / "app", app / "main" / "app"
        self.assertEqual((moved / "work.txt").read_text(), "uncommitted\n")
        self.assertEqual(git("branch", "--show-current", cwd=moved), "feat/inner")
        self.assertFalse((main / ".worktrees").exists())
        self.assertEqual(self.listed(main), [(main, False), (moved, False)])

    def test_epc_convert_worktrees_places_a_worktree_on_a_task_branch_as_a_feature(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git("branch", "feat/x", cwd=app)
        self.worktree(app, "task/feat/x/1", self.outside / "app-task")
        self.convert("--worktrees", cwd=app)
        self.assertEqual(
            git("branch", "--show-current", cwd=app / "task" / "feat" / "x" / "1" / "app"),
            "task/feat/x/1",
        )
        self.assertFalse((app / ".tasks").exists())

    def test_epc_convert_worktrees_refuses_a_detached_worktree_naming_git_switch_c(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        detached = self.outside / "app-detached"
        git("worktree", "add", "-q", "--detach", detached, cwd=app)
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--worktrees", cwd=app),
            f"epc convert: the worktree {detached} is detached, and a branch names its folder; run "
            f"`git -C {detached} switch -c <branch>`; then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_locked_a_mid_rebase_and_a_missing_worktree_each_with_its_fix_before_anything_moves(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        locked = self.worktree(
            app, "feat/locked", self.outside / "app-locked", "--lock", "--reason", "on a drive"
        )
        rebasing = self.worktree(app, "feat/rebasing", self.outside / "app-rebasing")
        (rebasing / "README.md").write_text("# rebasing\n")
        git("commit", "-qam", "feat: rebasing", cwd=rebasing)
        (app / "README.md").write_text("# main\n")
        git("commit", "-qam", "feat: main", cwd=app)
        self.assertEqual(
            run("git", "rebase", "-q", "main", cwd=rebasing, check=False).returncode, 1
        )
        missing = self.worktree(app, "feat/missing", self.outside / "app-missing")
        shutil.rmtree(missing)
        before = snapshot(self.outside)
        stderr = self.refused("--worktrees", cwd=app)
        self.assertIn(
            f"the worktree {locked} is locked (on a drive); run `git -C {app} worktree unlock {locked}`; then convert",
            stderr,
        )
        self.assertIn(
            f"the worktree {rebasing} is in the middle of a rebase; finish or abort the rebase, then convert",
            stderr,
        )
        self.assertIn(
            f"the worktree {missing} is missing; bring it back, or run `git -C {app} worktree remove {missing}`; "
            "then convert",
            stderr,
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_each_convert_refusal_states_whose_fix_it_is_where_it_is_made(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        locked = self.worktree(app, "feat/locked", self.outside / "app-locked", "--lock")
        rebasing = self.worktree(app, "feat/rebasing", self.outside / "app-rebasing")
        (rebasing / "README.md").write_text("# rebasing\n")
        git("commit", "-qam", "feat: rebasing", cwd=rebasing)
        (app / "README.md").write_text("# main\n")
        git("commit", "-qam", "feat: main", cwd=app)
        self.assertEqual(
            run("git", "rebase", "-q", "main", cwd=rebasing, check=False).returncode, 1
        )
        missing = self.worktree(app, "feat/missing", self.outside / "app-missing")
        shutil.rmtree(missing)
        lone = self.checkout(self.remote(name="lone"), self.outside / "lone")
        git("remote", "remove", "origin", cwd=lone)
        with mock.patch.dict(os.environ, self.env, clear=True):
            root, moves, refusals = workspace.in_place(app)
            plan = workspace.Plan(root, None, moves, refusals, worktrees=True)
            origin = workspace.in_place(lone)[2]
        self.assertEqual(
            {refusal.reason: refusal.user for refusal in plan.refusals},
            {
                f"the worktree {locked} is locked (added with --lock)": False,
                f"the worktree {rebasing} is in the middle of a rebase": True,
                f"the worktree {missing} is missing": True,
            },
        )
        self.assertEqual(
            [(type(refusal), refusal.user) for refusal in origin], [(workspace.OriginRefusal, True)]
        )

    def test_epc_convert_worktrees_refuses_a_branch_folder_that_is_another_checkout(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        self.checkout(self.remote(name="lib"), self.outside / "lib")
        foreign = self.checkout(self.remote(name="other"), self.outside / "feat/x")
        tree = self.worktree(app, "feat/x", self.outside / "app-x")
        before = snapshot(self.outside)
        refused = self.refused("app", "lib", "--worktrees", cwd=self.outside)
        for named in (
            f"the checkout {foreign};",
            f"move it aside, or run `git -C {tree} branch -m",
        ):
            self.assertIn(named, refused)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_branch_folder_that_is_a_bare_repo(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        foreign = self.outside / "feat/x"
        run("git", "clone", "-q", "--bare", self.remote(name="other"), foreign, cwd=self.dir)
        tree = self.worktree(app, "feat/x", self.outside / "app-x")
        before = snapshot(self.outside)
        refused = self.refused("app", "--dir", ".", "--worktrees", cwd=self.outside)
        for named in (f"the bare repo {foreign};", f"git -C {tree} branch -m"):
            self.assertIn(named, refused)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_worktrees_of_two_repos_whose_branch_folders_clash_naming_both(
        self,
    ) -> None:
        remotes = {name: self.remote(name=name) for name in ("app", "lib")}
        for case, branches in enumerate((("feat/a", "feat/a/b"), ("feat/x", "Feat/y"))):
            with self.subTest(branches=branches):
                folder = self.outside / str(case)
                for (name, remote), branch in zip(remotes.items(), branches):
                    checkout = self.checkout(remote, folder / name)
                    self.worktree(checkout, branch, folder / f"{name}-tree")
                before = snapshot(folder)
                refused = self.refused("app", "lib", "--worktrees", cwd=folder)
                for branch in branches:
                    self.assertRegex(refused, rf"branch {branch}[ ;]")
                self.assertEqual(snapshot(folder), before)

    def test_epc_convert_worktrees_refuses_a_branch_folder_holding_a_file(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        tree = self.worktree(app, "feat/x", self.outside / "app-x")
        (self.outside / "feat").write_text("mine\n")
        before = snapshot(self.outside)
        refused = self.refused("app", "--dir", ".", "--worktrees", cwd=self.outside)
        for named in (f"the file {self.outside / 'feat'};", f"git -C {tree} branch -m"):
            self.assertIn(named, refused)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_branch_folder_behind_a_symlink(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        tree = self.worktree(app, "feat/x", self.outside / "app-x")
        elsewhere = self.outside / "elsewhere"
        elsewhere.mkdir()
        (self.outside / "feat").symlink_to(elsewhere)
        before = snapshot(self.outside)
        refused = self.refused("app", "--dir", ".", "--worktrees", cwd=self.outside)
        for named in (f"the symlink {self.outside / 'feat'};", f"git -C {tree} branch -m"):
            self.assertIn(named, refused)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_branch_folder_under_a_checkout_it_leaves(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        foreign = self.checkout(self.remote(name="other"), self.outside / "feat")
        self.worktree(app, "feat/x", self.outside / "app-x")
        before = snapshot(self.outside)
        self.assertIn(
            f"the checkout {foreign};",
            self.refused("app", "--dir", ".", "--worktrees", cwd=self.outside),
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_refuses_a_branch_folder_clashing_with_a_worktree_of_a_repo_the_workspace_lists(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        self.worktree(app, "feat/a", self.outside / "app-a")
        self.convert("--worktrees", cwd=app)
        lib = self.checkout(self.remote(name="lib"), self.outside / "lib")
        self.worktree(lib, "feat/a/b", self.outside / "lib-b")
        before = snapshot(self.outside)
        self.assertIn(
            "the folder of the branch feat/a;",
            self.refused("lib", "--dir", "app", "--worktrees", cwd=self.outside),
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_takes_a_branch_folder_holding_a_checkout_its_primary_carries(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        nested = self.checkout(self.remote(name="other"), app / "feat/x")
        with open(app / ".git" / "info" / "exclude", "a") as exclude:
            exclude.write("/feat/x/\n")
        tree = self.worktree(app, "feat/x", self.outside / "app-x")
        self.convert("--worktrees", cwd=app)
        self.assertFalse((nested / ".git").exists())
        self.assertTrue((app / "main" / "app" / "feat/x" / ".git").is_dir())
        self.assertEqual(git("branch", "--show-current", cwd=app / "feat/x" / "app"), "feat/x")
        self.assertFalse(tree.exists())

    def test_epc_convert_worktrees_takes_a_branch_folder_that_is_the_home_of_a_bare_repo_it_converts(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        home = self.outside / "feat/y"
        run("git", "clone", "-q", "--bare", self.remote(name="lib"), home / ".bare", cwd=self.dir)
        (home / ".git").write_text("gitdir: ./.bare\n")
        git("worktree", "add", "-q", home / "main", "main", cwd=home / ".bare")
        self.worktree(app, "feat/y", self.outside / "app-y")
        self.convert("app", "feat/y", "--worktrees", "--dir", ".", cwd=self.outside)
        self.assertEqual(git("branch", "--show-current", cwd=home / "app"), "feat/y")
        self.assertEqual(git("branch", "--show-current", cwd=self.outside / "main" / "lib"), "main")

    def test_epc_convert_worktrees_refuses_a_branch_folder_that_is_a_checkout_inside_a_bare_repos_home(
        self,
    ) -> None:
        home = self.outside / "proj"
        run("git", "clone", "-q", "--bare", self.remote(), home / ".bare", cwd=self.dir)
        (home / ".git").write_text("gitdir: ./.bare\n")
        git("worktree", "add", "-q", home / "main", "main", cwd=home / ".bare")
        tree = self.worktree(home / ".bare", "feat/x", home / "feature")
        foreign = self.checkout(self.remote(name="other"), home / "feat/x")
        before = snapshot(self.outside)
        refused = self.refused("--worktrees", cwd=home)
        for named in (f"the checkout {foreign};", f"git -C {tree} branch -m"):
            self.assertIn(named, refused)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_takes_a_branch_folder_the_plan_moves_named_in_another_case(
        self,
    ) -> None:
        probe = self.outside / "Probe"
        probe.mkdir()
        if not (self.outside / "probe").exists():
            self.skipTest("a case-sensitive filesystem")
        app = self.checkout(self.remote(), self.outside / "app")
        self.checkout(self.remote(name="other"), self.outside / "Feat/X")
        self.worktree(app, "feat/x", self.outside / "app-x")
        self.convert("app", "Feat/X", "--worktrees", "--dir", ".", cwd=self.outside)
        self.assertEqual(
            git("branch", "--show-current", cwd=self.outside / "feat/x" / "app"), "feat/x"
        )
        self.assertEqual(
            sorted(p.name for p in (self.outside / "main").iterdir()), ["app", "other"]
        )

    def test_epc_convert_worktrees_refuses_two_worktrees_of_a_repo_on_one_branch(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        first = self.worktree(app, "feat/x", self.outside / "app-first")
        second = self.outside / "app-second"
        git("worktree", "add", "-q", "-f", second, "feat/x", cwd=app)
        before = snapshot(self.outside)
        refused = self.refused("--worktrees", cwd=app)
        for named in (
            f"{first} and {second} hold the one branch feat/x",
            "`git -C <worktree> switch -c <type>/<slug>`",
        ):
            self.assertIn(named, refused)
        self.assertEqual(snapshot(self.outside), before)
        git("switch", "-q", "-c", "feat/y", cwd=second)
        self.convert("--worktrees", cwd=app)
        for branch in ("feat/x", "feat/y"):
            with self.subTest(branch=branch):
                self.assertEqual(git("branch", "--show-current", cwd=app / branch / "app"), branch)

    def test_epc_convert_worktrees_keeps_each_worktree_working_where_the_repo_links_worktrees_by_relative_paths(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git(
            "-c",
            "worktree.useRelativePaths=true",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/beside",
            self.outside / "app-feature",
            cwd=app,
        )
        if Path(
            (self.outside / "app-feature" / ".git").read_text()[len("gitdir: ") :].strip()
        ).is_absolute():
            self.skipTest("this git writes an absolute path in a worktree's .git file")
        git(
            "-c",
            "worktree.useRelativePaths=true",
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/inner",
            app / "trees" / "inner",
            cwd=app,
        )
        self.convert("--worktrees", cwd=app)
        main = app / "main" / "app"
        moved = [app / "feat/beside" / "app", app / "feat/inner" / "app"]
        self.assertEqual(self.listed(main), [(main, False), *((path, False) for path in moved)])
        for worktree in moved:
            with self.subTest(worktree=worktree.parent.name):
                self.assertEqual(git("status", "--porcelain", cwd=worktree), "")
                self.assertEqual(
                    Path(
                        git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=worktree)
                    ),
                    main / ".git",
                )

    def test_epc_convert_worktrees_runs_setup_in_each_moved_worktree(self) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        self.worktree(app, "feat/beside", self.outside / "app-feature")
        self.convert("--worktrees", cwd=app)
        self.assertEqual(
            sorted(self.log.read_text().splitlines()),
            [f"setup {app / 'feat/beside' / 'app'}", f"setup {app / 'main' / 'app'}"],
        )

    def features(self, app: Path) -> tuple[tuple[Path, str], tuple[Path, str]]:
        """Two stacked feature worktrees, each as (path, start)."""
        first = self.worktree(app, "feat/a", self.outside / "app-a")
        (first / "a.txt").write_text("a\n")
        git("add", "a.txt", cwd=first)
        git("commit", "-qm", "feat: a", cwd=first)
        second = self.worktree_with_start(app, "feat/b", self.outside / "app-b", "feat/a")
        (second / "b.txt").write_text("b\n")
        git("add", "b.txt", cwd=second)
        git("commit", "-qm", "feat: b", cwd=second)
        return (first, git("rev-parse", "main", cwd=app)), (
            second,
            git("rev-parse", "feat/a", cwd=app),
        )

    def base_line(self, main: Path, branch: str, base: str, start: str) -> str:
        return (
            f"epc: the feature {branch} of app: base {base}, start {start[:12]}; run "
            f"`git -C {main} config branch.{branch}.epicycleBase {base} && "
            f"git -C {main} config branch.{branch}.epicycleStart {start}`\n"
        )

    def worktree_with_start(self, app: Path, branch: str, path: Path, start: str) -> Path:
        git("worktree", "add", "-q", "-b", branch, path, start, cwd=app)
        return path

    def test_epc_convert_worktrees_prints_a_suggested_base_for_each_feature_with_its_git_config_command_and_writes_none(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        (_, start_a), (_, start_b) = self.features(app)
        out = self.convert("--worktrees", cwd=app).stdout
        main = app / "main" / "app"
        self.assertIn(self.base_line(main, "feat/a", "main", start_a), out)
        self.assertIn(self.base_line(main, "feat/b", "feat/a", start_b), out)
        for branch in ("feat/a", "feat/b"):
            for key in ("epicycleBase", "epicycleStart"):
                self.assertEqual(
                    run(
                        "git", "config", "--get", f"branch.{branch}.{key}", cwd=main, check=False
                    ).stdout,
                    "",
                )

    def test_epc_convert_worktrees_moves_a_worktree_nested_in_another_moving_worktree_to_its_branch_folder(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        for outer_branch, inner_branch in (
            ("feat/outer", "feat/zinner"),
            ("feat/zouter", "feat/ainner"),
        ):
            with self.subTest(outer=outer_branch):
                outer = self.worktree(app, outer_branch, self.outside / f"{outer_branch[5:]}-tree")
                self.worktree(app, inner_branch, outer / "inner")
                result = self.run_convert("--worktrees", "--dry-run", cwd=app)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.convert("--worktrees", cwd=app)
        main = app / "main" / "app"
        branches = ("feat/outer", "feat/zinner", "feat/zouter", "feat/ainner")
        moved = [app / branch / "app" for branch in branches]
        for branch, worktree in zip(branches, moved):
            self.assertEqual(git("branch", "--show-current", cwd=worktree), branch)
            self.assertFalse((worktree / "inner").exists())
        self.assertEqual(
            sorted(self.listed(main)), sorted([(main, False), *((path, False) for path in moved)])
        )

    def test_epc_convert_worktrees_refuses_a_branch_folder_the_layout_keeps_ignoring_case(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git("branch", "-m", "main", "trunk", cwd=app)
        kept = self.worktree(app, "Main", self.outside / "app-main")
        before = snapshot(self.outside)
        self.assertEqual(
            self.refused("--worktrees", cwd=app),
            f"epc convert: the branch Main of the worktree {kept} takes a folder the layout keeps; run "
            f"`git -C {kept} branch -m <type>/<slug>`; then convert\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_gives_each_feature_folder_it_fills_the_peers_of_the_other_repos(
        self,
    ) -> None:
        ws = self.outside / "ws"
        app = self.checkout(self.remote(), ws / "app")
        lib = self.checkout(self.remote(name="lib"), ws / "lib")
        self.worktree(app, "feat/x", self.outside / "app-x")
        self.worktree(lib, "feat/y", self.outside / "lib-y")
        git("config", "branch.feat/y.epicyclePeers", "none", cwd=lib)
        out = self.convert("app", "lib", "--worktrees", "--dry-run", cwd=ws).stdout
        peer = ws / "feat/x" / "lib"
        self.assertIn(f"epc: add a peer of lib at {peer}, at its origin's default branch\n", out)
        self.assertNotIn(f"a peer of app at {ws / 'feat/y' / 'app'}", out)
        self.convert("app", "lib", "--worktrees", cwd=ws)
        self.assertEqual(sorted(p.name for p in (ws / "feat/x").iterdir()), ["app", "lib"])
        self.assertEqual(sorted(p.name for p in (ws / "feat/y").iterdir()), ["lib"])
        main = ws / "main" / "lib"
        self.assertIn("locked epicycle peer", git("worktree", "list", "--porcelain", cwd=main))
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=peer), git("rev-parse", "origin/main", cwd=main)
        )

    def test_epc_convert_worktrees_suggests_as_base_a_feature_already_at_its_place_its_head_equal_or_behind(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        main = ws / "main" / "app"
        placed = self.worktree(main, "feat/a", ws / "feat/a" / "app")
        (placed / "a.txt").write_text("a\n")
        git("add", "a.txt", cwd=placed)
        git("commit", "-qm", "feat: a", cwd=placed)
        stray = self.worktree_with_start(main, "feat/b", self.outside / "app-b", "feat/a")
        (stray / "b.txt").write_text("b\n")
        git("add", "b.txt", cwd=stray)
        git("commit", "-qm", "feat: b", cwd=stray)
        out = self.convert("--worktrees", "--dry-run", cwd=ws).stdout
        self.assertIn(
            self.base_line(main, "feat/b", "feat/a", git("rev-parse", "feat/a", cwd=main)), out
        )
        self.worktree_with_start(main, "feat/c", self.outside / "app-c", "feat/a")
        out = self.convert("--worktrees", "--dry-run", cwd=ws).stdout
        self.assertIn(
            self.base_line(main, "feat/c", "feat/a", git("rev-parse", "feat/a", cwd=main)), out
        )

    def test_a_failed_worktree_move_puts_every_checkout_and_worktree_back(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        trees = self.outside / "trees"
        beside = self.worktree(app, "feat/beside", trees / "app-feature")
        before = unstamped_folders(snapshot(self.outside))
        writable = self.unwritable(trees)
        stderr = self.refused("--worktrees", cwd=app)
        self.assertTrue(
            stderr.startswith("epc convert: cannot move the checkouts, and moved none: "), stderr
        )
        writable()
        self.assertEqual(unstamped_folders(snapshot(self.outside)), before)
        self.assertEqual(self.listed(app), [(app, False), (beside, False)])

    def test_epc_convert_removes_a_folder_its_moves_emptied(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        trees = self.outside / "trees"
        self.worktree(app, "feat/beside", trees / "app-feature")
        out = self.convert("--worktrees", cwd=app).stdout
        self.assertIn(f"epc: removed {trees}, which the moves emptied\n", out)
        self.assertFalse(trees.exists())
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["app"])

    def test_epc_convert_in_a_workspace_prints_that_it_is_already_the_workspace_and_changes_nothing(
        self,
    ) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        self.convert(cwd=app)
        before = snapshot(self.outside)
        out = self.convert(cwd=app / "main" / "app").stdout
        self.assertIn(f"epc: {app} is already the workspace; convert lays it out again\n", out)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_in_a_workspace_moves_a_worktree_outside_it_to_its_place_and_leaves_peers_where_they_are(
        self,
    ) -> None:
        ws = self.outside / "ws"
        self.checkout(self.remote(), ws / "app")
        self.checkout(self.remote(name="lib"), ws / "lib")
        self.convert("app", "lib", cwd=ws)
        app, lib = ws / "main" / "app", ws / "main" / "lib"
        feature = self.worktree(app, "feat/x", ws / "feat/x" / "app")
        peer = ws / "feat/x" / "lib"
        git(
            "worktree",
            "add",
            "-q",
            "--detach",
            "--lock",
            "--reason",
            "epicycle peer",
            peer,
            cwd=lib,
        )
        stray = self.worktree(app, "fix/y", self.outside / "app-fix")
        self.assertEqual(
            self.refused(cwd=stray),
            f"epc convert: {stray} is a linked worktree of the workspace {ws}; run "
            f"`epc convert --worktrees {ws}`\n",
        )
        self.assertIn(f"the linked worktrees {stray} sit outside the layout", self.refused(cwd=ws))
        out = self.convert("--worktrees", cwd=ws).stdout
        self.assertIn(f"epc: {ws} is already the workspace; convert lays it out again\n", out)
        self.assertIn(f"epc: move the linked worktree {stray} to {ws / 'fix/y' / 'app'}\n", out)
        self.assertEqual(git("branch", "--show-current", cwd=ws / "fix/y" / "app"), "fix/y")
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(
            self.listed(lib), [(lib, False), (peer, False), (ws / "fix/y" / "lib", False)]
        )
        self.assertEqual(git("rev-parse", "HEAD", cwd=peer), git("rev-parse", "HEAD", cwd=lib))
        self.assertFalse(stray.exists())

    def test_epc_convert_worktrees_moves_a_worktree_in_another_branchs_folder_to_its_own(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        app = ws / "main" / "app"
        stray = self.worktree(app, "feat/x", ws / "fix" / "y" / "app")
        (stray / "wip.txt").write_text("wip\n")
        self.convert("--worktrees", cwd=ws)
        moved = ws / "feat" / "x" / "app"
        self.assertEqual(git("status", "--porcelain", cwd=moved), "?? wip.txt")
        self.assertEqual((moved / "wip.txt").read_text(), "wip\n")
        self.assertFalse((ws / "fix").exists())

    def test_epc_convert_worktrees_refuses_to_move_a_worktree_onto_a_deleted_peers_path(
        self,
    ) -> None:
        ws = self.outside / "ws"
        self.checkout(self.remote(), ws / "app")
        self.checkout(self.remote(name="lib"), ws / "lib")
        self.convert("app", "lib", cwd=ws)
        lib = ws / "main" / "lib"
        peer = ws / "feat" / "x" / "lib"
        peering = ("--detach", "--lock", "--reason", "epicycle peer")
        git("worktree", "add", "-q", *peering, peer, cwd=lib)
        shutil.rmtree(peer)
        stray = self.worktree(lib, "feat/x", ws / "odd" / "lib")
        before = snapshot(self.outside)
        stderr = self.refused("--worktrees", cwd=ws)
        self.assertEqual(snapshot(self.outside), before)
        self.assertIn(f"the worktree {peer} is missing", stderr)
        command = f"git -C {lib} worktree remove -f -f {peer}"
        self.assertIn(f"`{command}`", stderr)
        run(*shlex.split(command), cwd=ws)
        self.convert("--worktrees", cwd=ws)
        self.assertEqual(git("branch", "--show-current", cwd=peer), "feat/x")
        self.assertFalse(stray.exists())

    def test_epc_convert_worktrees_leaves_peers_tasks_and_detached_worktrees_at_their_places(
        self,
    ) -> None:
        ws = self.outside / "ws"
        self.checkout(self.remote(), ws / "app")
        self.checkout(self.remote(name="lib"), ws / "lib")
        self.convert("app", "lib", cwd=ws)
        app, lib = ws / "main" / "app", ws / "main" / "lib"
        feature = self.worktree(app, "feat/x", ws / "feat" / "x" / "app")
        peer = ws / "feat" / "x" / "lib"
        task = ws / ".tasks" / "feat" / "x" / "app-1.1" / "app"
        detached = ws / "feat" / "z" / "app"
        peering = ("--detach", "--lock", "--reason", "epicycle peer")
        git("worktree", "add", "-q", *peering, peer, cwd=lib)
        git("worktree", "add", "-q", "-b", "task/feat/x/app-1.1", task, "feat/x", cwd=app)
        git("worktree", "add", "-q", "--detach", detached, cwd=app)
        out = self.convert("--worktrees", cwd=ws).stdout
        self.assertNotIn("move the linked worktree", out)
        self.assertEqual(
            sorted(self.listed(app)),
            sorted((path, False) for path in (app, feature, task, detached)),
        )
        self.assertEqual(self.listed(lib), [(lib, False), (peer, False)])

    def test_epc_convert_of_a_folder_inside_a_workspace_that_is_no_checkout_of_it_refuses_naming_it(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        other = self.checkout(self.remote(name="other"), ws / "stuff" / "other")
        before = snapshot(self.outside)
        for cwd in (other, other.parent):
            with self.subTest(cwd=cwd.name):
                self.assertEqual(
                    self.refused(cwd=cwd),
                    f"epc convert: {other} sits in the workspace {ws} and is no checkout of the workspace; move it "
                    f"out of the workspace, then run `epc convert <path> --dir {ws}`\n",
                )
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dir_at_a_workspace_with_worktrees_brings_a_checkouts_worktrees_with_it(
        self,
    ) -> None:
        ws = self.checkout(self.pinned(), self.outside / "ws")
        self.convert(cwd=ws)
        lib = self.checkout(self.remote(name="lib"), self.outside / "elsewhere" / "lib")
        beside = self.worktree(lib, "fix/y", self.outside / "elsewhere" / "lib-fix")
        self.convert(str(lib), "--dir", "ws", "--worktrees", cwd=self.outside)
        moved = ws / "fix/y" / "lib"
        self.assertFalse(beside.exists())
        self.assertEqual(git("branch", "--show-current", cwd=moved), "fix/y")
        self.assertEqual(
            self.listed(ws / "main" / "lib"), [(ws / "main" / "lib", False), (moved, False)]
        )

    def test_epc_convert_dry_run_worktrees_prints_each_worktree_move_and_suggested_base_and_changes_no_file(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        (first, start_a), (second, start_b) = self.features(app)
        before = snapshot(self.outside)
        out = self.convert("--worktrees", "--dry-run", cwd=app).stdout
        main = app / "main" / "app"
        self.assertIn(f"epc: move the linked worktree {first} to {app / 'feat/a' / 'app'}\n", out)
        self.assertIn(f"epc: move the linked worktree {second} to {app / 'feat/b' / 'app'}\n", out)
        self.assertIn(self.base_line(main, "feat/a", "main", start_a), out)
        self.assertIn(self.base_line(main, "feat/b", "feat/a", start_b), out)
        self.assertTrue(out.endswith("epc: a dry run: changed nothing\n"), out)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_worktrees_moves_a_worktree_to_its_branch_folder_under_the_reftable_ref_format(
        self,
    ) -> None:
        source = self.dir / "reftable" / "app"
        made = run(
            "git",
            "init",
            "-q",
            "--ref-format=reftable",
            "-b",
            "main",
            source,
            cwd=self.dir,
            check=False,
        )
        if made.returncode != 0:
            self.skipTest(f"this git lacks the reftable ref format: {made.stderr.strip()}")
        git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=source)
        app = self.outside / "app"
        run("git", "clone", "-q", "--ref-format=reftable", source, app, cwd=self.dir)
        self.worktree(app, "feat/beside", self.outside / "app-feature")
        self.convert("--worktrees", cwd=app)
        self.assertEqual(
            git("branch", "--show-current", cwd=app / "feat/beside" / "app"), "feat/beside"
        )

    def test_a_second_convert_changes_no_file(self) -> None:
        app = self.checkout(self.pinned(), self.outside / "app")
        git("worktree", "add", "-q", "-b", "feat/beside", self.outside / "app-feature", cwd=app)
        self.convert("--worktrees", cwd=app)
        before = snapshot(self.outside)
        for cwd in (app, app / "main" / "app" / "src"):
            with self.subTest(cwd=str(cwd.relative_to(app))):
                self.convert(cwd=cwd)
                self.assertEqual(snapshot(self.outside), before)


if __name__ == "__main__":
    unittest.main()
