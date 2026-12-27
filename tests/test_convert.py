"""epc convert (bin/epc, lib/epicycle/convert.py): a workspace built around checkouts in place."""

from __future__ import annotations

import contextlib
import json
import os
import re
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
from test_clone import other_release
from test_clone import release_kit
from test_clone import snapshot
from test_epicycle import ENV
from test_epicycle import EPC as CHECKOUT_EPC
from test_epicycle import ROOT
from test_epicycle import git
from test_epicycle import release_epc
from test_epicycle import run
from test_tracking import overtaken

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import convert  # noqa: E402
from epicycle import hooks  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle.convert import Plan  # noqa: E402
from epicycle.git import Failure  # noqa: E402

# The harness files a workspace of the fixture kit holds at its root (lib/epicycle/harness.py).
HARNESS = [".claude", ".codex", ".gitignore", ".ignore", ".vscode", "AGENTS.md", "CLAUDE.md"]

# What snapshot returns, and the same with a mtime left out.
Snapshot = dict[str, tuple[str | bytes | None, int, int]]
Unstamped = dict[str, tuple[str | bytes | None, int, int | None]]


# setUpModule's folder, the index page that has the fixture kit's releases, and release_epc's epc.
TMP: Path
INDEX: Path
EPC: Path


def setUpModule() -> None:
    global TMP, INDEX, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-convert-test.")).resolve()
    INDEX = release_kit(TMP)
    EPC = release_epc(TMP / "kit")


def tearDownModule() -> None:
    shutil.rmtree(TMP)


def commands(refused: str) -> list[str]:
    """The commands a refusal prints."""
    return re.findall(r"`((?:epc|git|mv) [^`]*)`", refused)


def without(tree: Snapshot, *prefixes: str) -> Snapshot:
    return {
        path: entry
        for path, entry in tree.items()
        if not any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)
    }


def unstamped(tree: Snapshot, folder: str) -> Unstamped:
    content, mode, _ = tree[folder]
    return dict(tree, **{folder: (content, mode, None)})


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
            EPICYCLE_INDEX=INDEX.as_uri(),
            KIT_TEST_LOG=str(self.log),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        # A Plan made in this process pins the release too, and takes it from the test's index.
        releases = {name: self.env[name] for name in ("EPICYCLE_CACHE", "EPICYCLE_INDEX")}
        for patch in (
            mock.patch.object(launcher, "KIT", EPC.parent.parent),
            mock.patch.dict(os.environ, releases),
        ):
            patch.start()
            self.addCleanup(patch.stop)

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
                "version": "v0.10.0",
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
                "version": "v0.10.0",
            },
        )
        self.assertEqual(sorted(p.name for p in (app / ".epicycle").iterdir()), ["v0.10.0"])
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
        out = self.convert(cwd=app).stdout
        main = app / "main" / "app"
        start = git("rev-parse", "main", cwd=main)
        self.assertIn(
            f"`git -C {main} switch main`, then "
            f"`git -C {main} config branch.topic.epicycleStart {start}`, then "
            "`epc feature start topic`\n",
            out,
        )
        # git writes the index, and epc its hooks to the config.
        kept, after = (
            unstamped(without(tree, ".git/index", ".git/config"), ".git")
            for tree in (before, snapshot(main))
        )
        self.assertEqual(after, kept)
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
            "epc: by hand: each repo's own agent settings (.mcp.json, a CLAUDE.md beside an AGENTS.md, and .claude/ but its skills and agents) load only in sessions opened "
            f"in that repo; move what the workspace needs to {app}\n",
            out,
        )

    def test_epc_convert_refuses_a_pin_that_cannot_run_before_anything_moves(self) -> None:
        config = {"version": "v0.8.0", "check": "true"}
        app = self.checkout(self.remote(config), self.outside / "app")
        before = snapshot(self.outside)
        stderr = self.refused(cwd=app)
        self.assertRegex(stderr, r"^epc convert: .* has no release v0\.8\.0")
        self.assertEqual(snapshot(self.outside), before)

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
                f"epc convert: cannot place the version folder of v0.10.0 beside {app}, "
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
            f"{folder / 'main' / 'app'}; run `epc convert <name>=<path>`; for several checkouts, "
            "name each and add `--dir <the workspace's folder>`\n"
            f"epc convert: {folder / 'main' / 'app'} exists; move it aside, then convert\n",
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
                refused = self.refused(cwd=checkout)
                self.assertIn(f"{checkout} is no primary checkout", refused)
                self.assertIn(
                    f"`git -C main/<the name that prints> fetch {checkout} <branch>:<type>/<slug>`",
                    refused,
                )
                self.assertEqual(snapshot(self.outside), before)

    def test_following_the_move_of_a_worktree_a_folder_borrows_lets_convert_run(self) -> None:
        remote = self.remote()
        linked = self.outside / "linked"
        self.worktree(self.checkout(remote, linked / "lib"), "feat/x", linked / "main")
        elsewhere = self.checkout(remote, self.outside / "elsewhere")
        borrowed = self.outside / "borrowed"
        self.checkout(remote, borrowed / "lib")
        self.worktree(elsewhere, "feat/y", borrowed / "main")
        for folder in (linked, borrowed):
            with self.subTest(folder=folder.name):
                before = snapshot(self.outside)
                refused = self.refused(cwd=folder)
                self.assertEqual(snapshot(self.outside), before)
                (command,) = commands(refused)
                new = self.dir / f"{folder.name}-tree"
                run(*shlex.split(command.replace("<new path>", str(new))), cwd=self.dir)
                out = self.convert("--worktrees", cwd=folder).stdout
                self.assertTrue((folder / "main" / "lib" / ".git").is_dir(), out)

    def follow(
        self, refused: str, cwd: Path, values: Mapping[str, object], upto: int | None = None
    ) -> Path:
        """Runs the first upto commands of the refusal refused as printed, each <…> filled from
        values, a list with each of its items, from cwd and then from the workspace folder a
        command builds, which it returns."""

        def fill(found: re.Match[str]) -> str:
            value = values[found[0]]
            return shlex.join(map(str, value if isinstance(value, list) else [value]))

        for command in commands(refused)[:upto]:
            args = shlex.split(re.sub(r"<[^>]*>(\.\.\.)?", fill, command))
            if args[0] == "epc":
                run(sys.executable, "-B", EPC, *args[1:], cwd=cwd, env=self.env)
            else:
                run(*args, cwd=cwd, env=self.env)
            if args[1] == "init":
                cwd = cwd / args[2]
            elif "--dir" in args:
                cwd = cwd / args[args.index("--dir") + 1]
        return cwd

    def assertBuilt(self, ws: Path, **branches: tuple[str, ...]) -> None:
        """ws passes epc doctor, and main/<repo> holds each branch of branches."""
        run(sys.executable, "-B", EPC, "doctor", cwd=ws, env=self.env)
        for repo, names in branches.items():
            held = git("branch", "--format=%(refname:short)", cwd=ws / "main" / repo).split()
            self.assertLessEqual(set(names), set(held), repo)

    def work(self, checkout: Path, branch: str) -> None:
        """Commits on a new branch of the checkout."""
        git("switch", "-q", "-c", branch, cwd=checkout)
        git("commit", "-q", "--allow-empty", "-m", f"feat: {branch}", cwd=checkout)

    def test_the_commands_of_the_refusal_of_two_clones_build_one_repo_holding_both(self) -> None:
        remote = self.remote()
        folder = self.outside / "project"
        app = self.checkout(remote, folder / "app")
        second = self.checkout(remote, folder / "app-2")
        self.checkout(self.remote(name="lib"), folder / "lib")
        self.work(second, "feat/second")
        refused = self.refused(cwd=folder)
        self.assertIn(f"{app}, {second} are clones of {remote};", refused)
        values = {"<path>...": [app, folder / "lib"], "<the workspace's folder>": folder}
        values.update({"<each other clone>": second, "<its repo's name>": "app"})
        values |= {"<branch>": "feat/second", "<type>": "feat", "<slug>": "brought"}
        ws = self.follow(refused, folder, values)
        self.assertEqual(ws, folder)
        self.assertBuilt(ws, app=("feat/brought",), lib=("main",))

    def test_another_clone_of_a_listed_repo_is_refused_with_the_fetch_that_brings_a_branch(
        self,
    ) -> None:
        remote = self.remote()
        ws = self.checkout(remote, self.outside / "ws")
        self.convert(cwd=ws)
        inside = self.checkout(remote, ws / "app-2")
        outside = self.checkout(remote, self.outside / "app")
        self.work(inside, "feat/inside")
        self.work(outside, "feat/outside")
        git("switch", "-q", "main", cwd=outside)
        git("commit", "-q", "--allow-empty", "-m", "fix: on main", cwd=outside)
        for args, cwd, clone, branch in (
            (("app-2",), ws, inside, "feat/inside"),
            ((outside, "--dir", ws), self.outside, outside, "feat/outside"),
        ):
            with self.subTest(clone=clone.name):
                before = snapshot(self.outside)
                refused = self.refused(*args, cwd=cwd)
                self.assertEqual(snapshot(self.outside), before)
                self.assertIn(f"{clone} is another clone of app;", refused)
                kind, slug = branch.split("/")
                self.follow(refused, ws, {"<branch>": branch, "<type>": kind, "<slug>": slug})
        # The default branch comes in under a new name.
        self.follow(refused, ws, {"<branch>": "main", "<type>": "fix", "<slug>": "from-main"})
        self.assertBuilt(ws, app=("feat/inside", "feat/outside", "fix/from-main"))
        self.assertEqual(
            git("rev-parse", "fix/from-main", cwd=ws / "main" / "app"),
            git("rev-parse", "main", cwd=outside),
        )

    def test_a_new_clone_of_a_repo_another_workspace_holds_converts_and_leaves_that_one_whole(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        listed = ws / "main" / "app"
        new = self.outside / "new"
        refused = self.refused(listed, "--dir", new, cwd=self.outside)
        self.assertIn(f"{listed} sits in the workspace {ws}; name a checkout outside {ws}", refused)
        clone = self.checkout(self.dir / "app.git", self.outside / "copy")
        self.convert(clone, "--dir", new, cwd=self.outside)
        self.assertBuilt(new, app=("main",))
        self.assertBuilt(ws, app=("main",))

    def test_each_refusal_of_a_checkouts_name_stands_on_its_own_line(self) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        other = self.checkout(self.remote(name="other"), self.outside / "other")
        unnamed = self.checkout(self.remote(name="lib"), self.outside / "unnamed")
        git("remote", "set-url", "origin", self.dir / "-x.git", cwd=unnamed)
        held, nameless = self.refused(
            f"app={other}", unnamed, "--dir", ws, cwd=self.outside
        ).splitlines()
        self.assertIn(f"the workspace {ws} holds app;", held)
        self.assertIn(f"name the checkout: <name>={other}", held)
        self.assertIn("takes the repo name '-x'", nameless)
        self.assertIn("`epc convert <name>=<path>`", nameless)

    def test_the_command_for_a_linked_worktree_of_a_workspace_quotes_its_folder(self) -> None:
        ws = self.checkout(self.remote(), self.outside / "my ws")
        self.convert(cwd=ws)
        tree = self.worktree(ws / "main" / "app", "feat/x", self.outside / "tree")
        self.assertEqual(
            commands(self.refused(tree, "--dir", "new", cwd=self.outside)),
            [f"epc convert --worktrees {shlex.quote(str(ws))}"],
        )

    def test_the_printed_moves_of_a_worktree_holding_others_leave_none_cut_off(self) -> None:
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "app")
        self.worktree(app, "other", folder / "feat")
        inner = self.worktree(app, "feat/inner", folder / "feat/inner/app")
        (inner / "kept.txt").write_text("kept\n")
        self.worktree(app, "feat/x", folder / "aaa")
        args = ("app", "--dir", ".", "--worktrees")
        result = self.run_convert(*args, cwd=folder)
        for attempt in range(4):
            if result.returncode == 0:
                break
            first = result.stderr.splitlines()[0]
            self.follow(first, folder, {"<new path>": self.dir / f"moved-{attempt}"})
            result = self.run_convert(*args, cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        listed = git("worktree", "list", "--porcelain", cwd=folder / "main" / "app")
        self.assertNotIn("prunable", listed)
        self.assertEqual((folder / "feat/inner" / "app" / "kept.txt").read_text(), "kept\n")

    def test_two_clones_with_an_ssh_and_an_https_origin_are_refused_as_one_repo(self) -> None:
        remote = self.remote()
        folder = self.outside / "project"
        urls = ("git@github.com:alice/app.git", "https://github.com/alice/app.git")
        for name, url in zip(("app", "app-2"), urls):
            checkout = self.checkout(remote, folder / name)
            git("remote", "set-url", "origin", url, cwd=checkout)
        self.assertIn(
            f"{folder / 'app'}, {folder / 'app-2'} are clones of {urls[0]};",
            self.refused(cwd=folder),
        )

    def test_the_commands_of_the_one_refusal_of_a_bare_repo_and_its_worktrees_build_a_workspace(
        self,
    ) -> None:
        for case, shared in (("alone", False), ("shared", True)):
            with self.subTest(case=case):
                folder = self.outside / case
                remote = self.remote(name=f"core-{case}")
                other = self.remote(name=f"lib-{case}")
                bare = folder / ".bare"
                run("git", "clone", "-q", "--bare", remote, bare, cwd=self.dir)
                trees = [self.worktree(bare, f"feat/{name}", folder / name) for name in ("x", "y")]
                git("commit", "-q", "--allow-empty", "-m", "feat: x", cwd=trees[0])
                lib = self.checkout(remote if shared else other, folder / "lib")
                (line,) = self.refused(cwd=folder).splitlines()
                self.assertIn(f"{bare} is a bare repo, which convert cannot move", line)
                self.assertIn(f"{trees[0]}, {trees[1]}", line)
                *todo, fetch = commands(line)
                self.assertEqual(todo[-1], "epc setup")
                ws = self.outside / f"{case}-ws"
                core = f"core-{case}"
                values = {"<new folder>": ws, "<its origin's URL>": remote}
                values["<the name that prints>"] = core
                values |= {"<path>": lib, "<that workspace>": ws}
                values |= {"<branch>": "feat/x", "<type>": "feat", "<slug>": "brought"}
                # The last two of todo add lib, a clone of the bare repo's origin where shared.
                todo = todo[:-2] if shared else todo
                self.follow(" ".join(f"`{c}`" for c in [*todo, fetch]), folder, values)
                if shared:
                    refused = self.refused(lib, "--dir", ws, cwd=folder)
                    self.assertIn(f"{lib} is another clone of {core};", refused)
                else:
                    self.assertTrue((ws / "main" / f"lib-{case}" / ".git").is_dir())
                self.assertBuilt(ws, **{core: ("feat/brought",)})

    def test_the_commands_of_two_bare_repos_build_one_workspace(self) -> None:
        folder = self.outside / "project"
        remotes = {name: self.remote(name=name) for name in ("app", "lib")}
        for name, remote in remotes.items():
            run("git", "clone", "-q", "--bare", remote, folder / f"{name}.git", cwd=self.dir)
        ws = self.outside / "ws"
        lines = self.refused(cwd=folder).splitlines()
        self.assertEqual(len(lines), 2)
        for first, line in zip((True, False), lines):
            (name,) = [n for n in remotes if f"{folder / n}.git is a bare repo" in line]
            # The second needs no epc init: the workspace stands.
            todo = commands(line)[0 if first else 1 : -3]
            values = {"<new folder>": ws, "<its origin's URL>": remotes[name]}
            values["<the name that prints>"] = name
            self.follow(" ".join(f"`{c}`" for c in todo), folder if first else ws, values)
        self.assertBuilt(ws, app=("main",), lib=("main",))

    def test_the_commands_of_the_refusal_of_a_bare_repo_without_origin_push_and_add_it(
        self,
    ) -> None:
        bare = self.outside / "project" / "app.git"
        run("git", "clone", "-q", "--bare", self.remote(), bare, cwd=self.dir)
        git("remote", "remove", "origin", cwd=bare)
        git("branch", "feat/x", cwd=bare)
        url = self.dir / "pushed" / "app.git"
        run("git", "init", "-q", "--bare", "-b", "main", url, cwd=self.dir)
        ws = self.outside / "ws"
        values = {"<url>": url, "<the name that prints>": "app", "<new folder>": ws}
        values |= {"<branch>": "feat/x", "<type>": "feat", "<slug>": "brought"}
        refused = self.refused(cwd=bare)
        self.assertIn(f"in a workspace outside {bare} ", refused)
        # No other checkout to add.
        *todo, _, _, fetch = commands(refused)
        self.follow(" ".join(f"`{c}`" for c in [*todo, fetch]), self.outside, values)
        self.assertBuilt(ws, app=("main", "feat/brought"))
        self.assertTrue(git("rev-parse", "origin/feat/x", cwd=ws / "main" / "app"))

    def test_the_command_of_the_refusal_of_a_folder_name_that_names_no_repo_builds_a_workspace(
        self,
    ) -> None:
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "my app")
        self.work(app, "feat/x")
        self.checkout(self.remote(name="lib"), folder / "lib")
        refused = self.refused(cwd=folder)
        self.assertIn("repos holds 'my app', which names no repo folder", refused)
        # Several checkouts: each one named, and the printed --dir added.
        (command,) = commands(refused)
        (flag,) = re.findall(r"`(--dir [^`]*)`", refused)
        named = f"{shlex.quote(f'app={app}')} lib={folder / 'lib'}"
        command = command.replace("<name>=<path>", named)
        flag = flag.replace("<the workspace's folder>", str(folder))
        run(EPC, *shlex.split(f"{command} {flag}")[1:], cwd=folder, env=self.env)
        self.assertBuilt(folder, app=("feat/x",), lib=("main",))

    def test_the_command_of_the_refusal_of_a_name_converts_one_checkout_in_place(self) -> None:
        source = self.remote(name="my app")
        app = self.checkout(source, self.outside / "q")
        refused = self.refused(cwd=app)
        self.assertIn("takes the repo name 'my app'", refused)
        self.follow(refused, app, {"<name>": "app", "<path>": app})
        self.assertBuilt(app, app=("main",))

    def test_one_relative_origin_of_two_repos_is_refused_with_the_command_that_makes_it_absolute(
        self,
    ) -> None:
        for present in (True, False):
            with self.subTest(present=present):
                folder = self.outside / str(present)
                checkouts = []
                for parent, name in (("a", "x"), ("b", "y")):
                    checkout = self.checkout(
                        self.remote(name=f"{name}-{present}"), folder / parent / name
                    )
                    git("remote", "set-url", "origin", "../o.git", cwd=checkout)
                    checkouts.append(checkout)
                    if present:
                        run("git", "init", "-q", "--bare", folder / parent / "o.git", cwd=self.dir)
                x, y = checkouts
                args = (f"x={x}", f"y={y}", "--dir", folder / "n", "--dry-run")
                result = self.run_convert(*args, cwd=folder)
                (line,) = [t for t in result.stdout.splitlines() if "refused: " in t]
                self.assertIn(f"{x} and {y} have the origin ../o.git", line)
                self.follow(line, folder, {"<path>": x, "<absolute path>": folder / "a" / "o.git"})
                self.convert(*args, cwd=folder)

    def test_the_commands_move_a_locked_worktree_or_one_with_submodules_out_of_one_that_moves(
        self,
    ) -> None:
        remote = self.remote()
        for case in ("locked", "submodule"):
            with self.subTest(case=case):
                folder = self.outside / case
                app = self.checkout(remote, folder / "app")
                self.worktree(app, "other", folder / "feat")
                options = ("--lock",) if case == "locked" else ()
                inner = self.worktree(app, "feat/inner", folder / "feat/inner/app", *options)
                if case == "submodule":
                    git(
                        "-c",
                        "protocol.file.allow=always",
                        "submodule",
                        "add",
                        "-q",
                        self.remote(name="sub"),
                        "sub",
                        cwd=inner,
                    )
                    git("commit", "-qm", "feat: sub", cwd=inner)
                    (inner / "sub" / "README.md").write_text("edited\n")
                args = ("app", "--dir", ".", "--worktrees")
                refused = self.refused(*args, cwd=folder)
                self.assertIn(f"{inner} sits in the worktree {folder / 'feat'},", refused)
                moved = self.dir / f"moved-{case}"
                for _ in range(3):
                    self.follow(refused, folder, {"<new path>": moved})
                    result = self.run_convert(*args, cwd=folder)
                    if result.returncode == 0:
                        break
                    refused = result.stderr
                self.assertEqual(result.returncode, 0, result.stderr)
                placed = folder / "feat/inner" / "app"
                self.assertEqual(git("branch", "--show-current", cwd=placed), "feat/inner")
                if case == "submodule":
                    self.assertEqual((placed / "sub" / "README.md").read_text(), "edited\n")
                    self.assertIn("sub", git("status", "--porcelain", cwd=placed))

    def test_epc_convert_refuses_a_workspace_folder_or_main_it_cannot_use_in_each_form_moving_nothing(
        self,
    ) -> None:
        remote = self.remote()
        lib = self.remote(name="lib")

        def bare(path: Path) -> Path:
            run("git", "clone", "-q", "--bare", remote, path, cwd=self.dir)
            return path

        elsewhere = self.checkout(remote, self.outside / "elsewhere")
        ws_git = bare(self.outside / "ws.git")
        # main: a bare repo, a linked worktree of a repo elsewhere or of the app beside it,
        # a worktree of a bare repo.
        mains = {
            "bare": lambda folder: bare(folder / "main"),
            "linked": lambda folder: self.worktree(elsewhere, "feat/linked", folder / "main"),
            "beside": lambda folder: self.worktree(folder / "app", "feat/beside", folder / "main"),
            "of-bare": lambda folder: self.worktree(ws_git, "feat/of-bare", folder / "main"),
            "symlinked": lambda folder: (folder / "main").symlink_to(elsewhere / "src"),
        }
        cases = []
        for name, make in mains.items():
            folder = self.outside / name
            self.checkout(remote, folder / "app")
            self.checkout(lib, folder / "lib")
            make(folder)
            away = self.checkout(remote, self.outside / f"{name}-away" / "app")
            main = folder / "main"
            cases += [
                (folder, (), main),
                (folder, ("app", "lib"), main),
                (self.outside, (str(away), "--dir", str(folder)), main),
            ]
        self.checkout(lib, ws_git / "sub" / "lib")
        app = str(self.outside / "bare-away" / "app")
        cases += [
            (self.outside, (app, "--dir", str(ws_git)), ws_git),
            (self.outside, (app, "--dir", str(ws_git / "new")), ws_git),
            (ws_git / "sub", (), ws_git),
        ]
        before = snapshot(self.outside)
        for cwd, args, named in cases:
            with self.subTest(cwd=cwd.name, args=args):
                self.assertIn(str(named), self.refused(*args, "--worktrees", cwd=cwd))
                self.assertEqual(snapshot(self.outside), before)

    def test_each_refusal_that_keeps_a_checkout_in_place_leaves_the_folder_as_it_was(self) -> None:
        remote = self.remote()
        lib = self.remote(name="lib")
        ws = self.checkout(lib, self.outside / "ws")
        self.convert(cwd=ws)
        app = self.checkout(remote, self.outside / "app")
        other = self.checkout(remote, self.outside / "two" / "app")
        named_lib = self.checkout(lib, self.outside / "named" / "lib")
        (self.outside / "full" / "main" / "app").mkdir(parents=True)
        (self.outside / "full" / "main" / "app" / "held").write_text("held\n")
        treed = self.checkout(remote, self.outside / "treed")
        self.worktree(treed, "feat/x", self.outside / "treed-x")
        (self.outside / "taken" / "feat/x" / "app").mkdir(parents=True)
        (self.outside / "taken" / "feat/x" / "app" / "held").write_text("held\n")
        lying = self.outside / "lying" / "feat/x"
        self.worktree(treed, "feat/y", lying)
        cases = (
            (("app", "--dir", "full"), (self.outside / "full" / "main" / "app",)),
            (("treed", "--dir", "taken"), (self.outside / "taken" / "feat/x" / "app",)),
            (("treed", "--dir", "lying"), (lying,)),
            (("app", "--dir", "ws/new"), (ws / "new", ws)),
            (("app", "--dir", "two/app/new"), (other / "new", other)),
            (("named/lib", "--dir", "ws"), (ws, named_lib)),
            (("ws/main/lib", "--dir", "out"), (ws / "main" / "lib", ws)),
            (("app", "two/app", "--dir", "out"), (app, other)),
        )
        before = snapshot(self.outside)
        for args, named in cases:
            with self.subTest(args=args):
                refused = self.refused(*args, "--worktrees", cwd=self.outside)
                for value in named:
                    self.assertIn(str(value), refused)
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_checkout_where_the_name_it_parks_it_at_exists(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        parked = self.outside / ".app.epicycle-move"
        parked.write_text("held\n")
        before = snapshot(self.outside)
        self.assertIn(f"{parked} exists; move it aside, then convert", self.refused(cwd=app))
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_bare_repo_and_a_linked_worktree_of_one_leaving_them_as_they_were(
        self,
    ) -> None:
        remote = self.remote()
        clone = self.outside / "clone.git"
        run("git", "clone", "-q", "--bare", remote, clone, cwd=self.dir)
        tree = self.worktree(clone, "feat/x", self.outside / "tree")
        folder = self.outside / "folder"
        held = self.checkout(remote, folder / "held")
        git("config", "core.bare", "true", cwd=held)
        before = snapshot(self.outside)
        for args, cwd, named in (
            ((), clone, (clone,)),
            (("--worktrees",), tree, (tree, clone)),
            (("clone.git", "--dir", "ws"), self.outside, (clone,)),
            (("tree", "--dir", "ws"), self.outside, (tree, clone)),
            ((), folder, (held, held / ".git")),
        ):
            with self.subTest(args=args, cwd=cwd.name):
                refused = self.refused(*args, cwd=cwd)
                for value in (*named, "git -C main/<the name that prints> fetch"):
                    self.assertIn(str(value), refused)
                self.assertEqual(snapshot(self.outside), before)

    def test_an_interrupted_convert_names_that_it_moved_none(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        root, moves, refusals = convert.in_place(app)
        plan = convert.Plan(root, None, moves, refusals, worktrees=True)
        with (
            mock.patch.object(convert, "place", side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(Failure) as raised:
                plan.run()
        self.assertEqual(str(raised.exception), "interrupted; moved none")

    def test_a_signal_held_to_the_end_of_converts_moves_stops_the_run_naming_the_rerun_and_the_setups_to_run(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        self.worktree(app, "feat/x", self.outside / "app-x")
        root, moves, refusals = convert.in_place(app)
        plan = convert.Plan(root, None, moves, refusals, worktrees=True)
        place, handler = convert.place, signal.getsignal(signal.SIGTERM)

        def signalled(
            moves: list[convert.Move],
            strays: list[convert.Worktree],
            linked: dict[str, list[convert.Worktree]],
        ) -> None:
            place(moves, strays, linked)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(convert, "place", side_effect=signalled),
        ):
            with self.assertRaises(Failure) as raised:
                plan.run()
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

    def rolls_back(self, stops: list[tuple[FunctionType, type[BaseException]]]) -> None:
        """stops are (stop, the exception place raises) pairs.
        Each stops a checkout and its linked worktree after every call place makes."""

        def state(proj: Path) -> tuple[object, str, list[tuple[Path, bool]]]:
            """The index is left out: git status refreshes it."""
            tree = {
                path: (content, mode)
                for path, (content, mode, _) in snapshot(proj).items()
                if not path.endswith("/index")
            }
            status = git("status", "--porcelain", cwd=proj / "app")
            return tree, status, self.listed(proj / "app")

        remote = self.remote()
        for stop, raised in stops:
            # Each round that stops leaves proj as it was, for the next round;
            # the last round converts the project.
            proj = self.outside / stop.__name__
            app = self.checkout(remote, proj / "app")
            self.worktree(app, "feat/x", proj / "feature")
            (app / "README.md").write_text("# staged\n")
            git("add", "README.md", cwd=app)
            before = state(proj)
            at = 0
            while True:
                at += 1
                root, moves, refusals = convert.in_place(app)
                plan = convert.Plan(root, None, moves, refusals, worktrees=True)
                self.assertEqual(plan.refusals, [])
                stand_ins = stop([], at)
                with contextlib.ExitStack() as stack:
                    stack.enter_context(
                        mock.patch.object(convert.os, "rename", stand_ins["rename"])
                    )
                    if "run" in stand_ins:
                        stack.enter_context(
                            mock.patch.object(convert.subprocess, "run", stand_ins["run"])
                        )
                    try:
                        convert.place(plan.moves, plan.strays, plan.linked)
                    except raised as error:
                        if raised is Failure:
                            self.assertTrue(
                                str(error).startswith(
                                    "cannot move the checkouts, and moved none: "
                                ),
                                error,
                            )
                    else:
                        break
                self.assertEqual(state(proj), before, f"{stop.__name__} at {at}")
            self.assertGreater(at, 3)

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

    def test_a_move_stopped_after_any_call_leaves_the_checkout_and_its_worktree_as_they_were(
        self,
    ) -> None:
        rename = os.rename

        def failing(calls: list[tuple[object, ...]], at: int) -> dict[str, Callable[..., object]]:
            def call(source: Path, target: Path) -> None:
                calls.append((source, target))
                if len(calls) == at:
                    raise OSError(28, "No space left on device")
                rename(source, target)

            return {"rename": call}

        def interrupted() -> NoReturn:
            raise KeyboardInterrupt

        def terminated() -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        self.rolls_back(
            [
                (failing, Failure),
                (self.stopping(interrupted), KeyboardInterrupt),
                (self.stopping(terminated), KeyboardInterrupt),
            ]
        )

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
                "version": "v0.10.0",
            },
        )
        self.assertIn(f"setup {ws / 'main' / 'lib'}", self.log.read_text().splitlines())
        before = snapshot(self.outside)
        self.convert("ws/main/lib", "--dir", "ws", cwd=self.outside)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refused_by_the_workspaces_config_or_lock_moves_no_checkout(self) -> None:
        ws = self.checkout(self.pinned(), self.outside / "ws")
        self.convert(cwd=ws)
        lib_remote = self.pinned(name="lib")
        lib = self.checkout(lib_remote, self.outside / "elsewhere" / "lib")
        before, held = snapshot(lib), self.config(ws)
        listed = json.loads(json.dumps(held))
        listed["repos"]["other"] = {"remotes": {"origin": str(lib_remote)}}
        path, blocked = ws / "epicycle.json", self.dir / "cache-file"
        blocked.write_text("")
        with self.subTest("an origin listed meanwhile"):
            refused = overtaken(
                ("convert", str(lib), "--dir", str(ws)),
                self.env,
                self.outside,
                "workspace",
                str(ws),
                lambda: path.write_text(json.dumps(listed)),
                EPC,
            )
            self.assertEqual(refused.returncode, 1, refused.stdout)
            self.assertIn(str(lib_remote), refused.stderr)
            self.assertEqual(snapshot(lib), before)
            self.assertEqual(self.config(ws), listed)
        path.write_text(json.dumps(held))
        with self.subTest("a cache that takes no lock"):
            env = dict(self.env, EPICYCLE_CACHE=str(blocked))
            args = (sys.executable, "-B", EPC, "convert", lib, "--dir", ws)
            result = run(*args, cwd=self.outside, env=env, check=False)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(f"allow writes to {blocked}", result.stderr)
            self.assertEqual(snapshot(lib), before)
            self.assertEqual(self.config(ws), held)
        path.chmod(0o444)
        if os.access(path, os.W_OK):  # root writes any file
            return
        with self.subTest("a read-only config"):
            args = (sys.executable, "-B", EPC, "convert", lib, "--dir", ws)
            result = run(*args, cwd=self.outside, env=self.env, check=False)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(f"run `chmod u+w {path}`", result.stderr)
            self.assertEqual(snapshot(lib), before)

    def test_epc_convert_in_a_folder_that_became_a_workspace_meanwhile_moves_no_checkout(
        self,
    ) -> None:
        ws = self.outside / "ws"
        lib = self.checkout(self.pinned(name="lib"), self.outside / "elsewhere" / "lib")
        before = snapshot(lib)
        theirs = json.dumps({"repos": {}, "version": "v0.10.0"})

        def made() -> None:
            ws.mkdir()
            (ws / "epicycle.json").write_text(theirs)

        refused = overtaken(
            ("convert", str(lib), "--dir", str(ws)),
            self.env,
            self.outside,
            "workspace",
            str(ws),
            made,
            EPC,
        )
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(str(ws), refused.stderr)
        self.assertEqual(snapshot(lib), before)
        self.assertEqual((ws / "epicycle.json").read_text(), theirs)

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
        self.assertIn("epc: pin the workspace at v0.10.0\n", out)
        self.assertIn(
            f"epc: refused: the worktree {beside} is locked (on a drive); wait until its holder ends, "
            f"or the user unlocks it with `git -C {lib} worktree unlock {beside}`; then convert\n",
            out,
        )
        self.assertIn(
            "epc: by hand: update paths to the old checkouts in scripts, aliases and editor "
            "settings\n",
            out,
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
            "--dry-run",
            cwd=app,
            env=dict(self.env, EPICYCLE_INDEX=(self.dir / "absent.json").as_uri()),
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

    def test_a_rollback_names_a_rename_whose_source_a_folder_took_again_as_left_moved(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        moved = self.outside / "moved"
        journal = convert.Journal()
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
        with mock.patch.object(convert.os, "rename", failing):
            with self.assertRaises(Failure) as raised:
                convert.place([convert.Move("app", app, app / "main" / "app")], [], {})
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

    def submodule_app(self, path: Path) -> Path:
        """A checkout at path with a submodule holding a nested one."""
        allow = ("-c", "protocol.file.allow=always")
        sub = self.checkout(self.remote(name="sub"), self.dir / "sub-work")
        git(*allow, "submodule", "add", "-q", self.remote(name="nested"), "nested", cwd=sub)
        git("commit", "-qm", "feat: nested", cwd=sub)
        app = self.checkout(self.remote(), path)
        git(*allow, "submodule", "add", "-q", sub, "sub", cwd=app)
        git("commit", "-qm", "feat: sub", cwd=app)
        return app

    def submodule_worktree(self, app: Path, branch: str, path: Path) -> Path:
        self.worktree(app, branch, path)
        allow = ("-c", "protocol.file.allow=always")
        git(*allow, "submodule", "update", "-q", "--init", "--recursive", cwd=path)
        return path

    def submodule_worktrees(self) -> tuple[Path, Path, Path]:
        """(app, a worktree beside it, one inside it), each worktree with a nested submodule
        and an edit in a submodule."""
        app = self.submodule_app(self.outside / "app")
        beside, inside = self.outside / "app-feature", app / "trees" / "inner"
        for worktree, branch, edited in (
            (beside, "feat/beside", "sub/nested"),
            (inside, "feat/inner", "sub"),
        ):
            self.submodule_worktree(app, branch, worktree)
            (worktree / edited / "src" / "code.txt").write_text("edited\n")
        return app, beside, inside

    def submodule_state(self, worktree: Path) -> list[str]:
        return [
            git("submodule", "status", "--recursive", cwd=worktree),
            *(
                git("status", "--porcelain", cwd=worktree / folder)
                for folder in (".", "sub", "sub/nested")
            ),
        ]

    def test_epc_convert_worktrees_moves_a_worktree_with_its_submodules_and_their_edits(
        self,
    ) -> None:
        app, beside, inside = self.submodule_worktrees()
        before = [self.submodule_state(worktree) for worktree in (beside, inside)]
        self.convert("--worktrees", cwd=app)
        moved = [app / "feat/beside" / "app", app / "feat/inner" / "app"]
        self.assertEqual([self.submodule_state(worktree) for worktree in moved], before)

    def test_epc_convert_keeps_the_submodules_of_a_worktree_that_stays_while_its_primary_moves(
        self,
    ) -> None:
        folder = self.outside / "project"
        app = self.submodule_app(folder / "app")
        stays = self.submodule_worktree(app, "feat/x", folder / "feat/x" / "app")
        before = self.submodule_state(stays)
        self.convert(cwd=folder)
        self.assertEqual(self.submodule_state(stays), before)

    def files(self) -> dict[str, tuple[str | bytes | None, int]]:
        tree = snapshot(self.outside).items()
        return {path: (content, mode) for path, (content, mode, _) in tree}

    def fails_moving(self, plan: Plan) -> None:
        """Stops the moves of plan after the relinks, and asserts that every file is as it was."""

        def failing(primary: Path, worktrees: list[convert.Worktree]) -> list[str]:
            for tree in worktrees:
                git("status", "--porcelain", cwd=tree.target)
            return ["stopped"]

        self.assertEqual(plan.refusals, [])
        before = self.files()
        with mock.patch.object(convert, "misplaced", failing):
            with self.assertRaisesRegex(Failure, "moved none: .*stopped"):
                convert.place(plan.moves, plan.strays, plan.linked)
        self.assertEqual(self.files(), before)

    def test_a_repo_in_a_worktree_that_keeps_its_own_git_folder_stays_as_it_is(self) -> None:
        app = self.submodule_app(self.outside / "app")
        beside = self.submodule_worktree(app, "feat/x", self.outside / "app-feature")
        self.checkout(self.remote(name="own"), beside / "own")
        git("submodule", "add", "-q", self.dir / "own.git", "own", cwd=beside)
        # A gitlink without a .gitmodules entry.
        self.checkout(self.dir / "own.git", beside / "emb")
        git("add", "emb", cwd=beside)
        root, moves, refusals = convert.in_place(app)
        self.fails_moving(convert.Plan(root, None, moves, refusals, worktrees=True))
        before = [snapshot(beside / name) for name in ("own", "emb")]
        self.convert("--worktrees", cwd=app)
        moved = app / "feat/x" / "app"
        self.assertEqual([snapshot(moved / name) for name in ("own", "emb")], before)

    def test_epc_convert_keeps_each_submodule_reading_whatever_the_index_and_its_config_say(
        self,
    ) -> None:
        app = self.submodule_app(self.outside / "app")
        trees = {
            name: self.submodule_worktree(app, f"feat/{name}", self.outside / f"app {name}")
            for name in ("unindexed-\u00e9", "renamed", "sparse", "absolute")
        }
        unindexed, renamed, sparse, absolute = trees.values()
        git("rm", "-q", "--cached", "sub", cwd=unindexed)
        modules = (renamed / ".gitmodules").read_text()
        (renamed / ".gitmodules").write_text(modules.replace('"sub"', '"libs/sub"'))
        git("sparse-checkout", "set", "src", cwd=sparse / "sub")
        git_dir = Path(git("rev-parse", "--absolute-git-dir", cwd=absolute / "sub"))
        (absolute / "sub" / ".git").write_text(f"gitdir: {git_dir}\n")
        git("config", "core.worktree", absolute / "sub", cwd=git_dir)
        for tree in trees.values():
            (tree / "sub" / "src" / "code.txt").write_text("edited\n")
        # A submodule git cannot read before the move.
        broken = self.submodule_worktree(app, "feat/broken", self.outside / "app broken")
        index = Path(git("rev-parse", "--absolute-git-dir", cwd=broken / "sub"), "index")
        index.write_text("no index\n")
        # A git dir naming the checkout of the primary's submodule, which names another.
        stale = Path(git("rev-parse", "--absolute-git-dir", cwd=sparse), "modules", "stale")
        shutil.copytree(app / ".git" / "modules" / "sub", stale)
        git("config", "--file", stale / "config", "core.worktree", app / "sub", cwd=app)

        def state(tree: Path) -> list[str]:
            return [
                git(*args, cwd=tree / folder)
                for folder in ("sub", "sub/nested")
                for args in (("status", "--porcelain"), ("rev-parse", "HEAD"))
            ]

        def absolute_links(tree: Path) -> list[bool]:
            sub = tree / "sub"
            link = (sub / ".git").read_text()[len("gitdir: ") :]
            return [os.path.isabs(p) for p in (link, git("config", "core.worktree", cwd=sub))]

        before = {name: (state(tree), absolute_links(tree)) for name, tree in trees.items()}
        self.assertEqual(before["absolute"][1], [True, True])
        self.convert("--worktrees", cwd=app)
        for name, expected in before.items():
            with self.subTest(name=name):
                moved = app / "feat" / name / "app"
                self.assertEqual((state(moved), absolute_links(moved)), expected)
                top = git("rev-parse", "--show-toplevel", cwd=moved / "sub")
                self.assertEqual(Path(top), moved / "sub")
        top = git("rev-parse", "--show-toplevel", cwd=app / "feat/broken/app" / "sub")
        self.assertEqual(Path(top), app / "feat/broken/app" / "sub")
        main = app / "main" / "app"
        git_dir = git("rev-parse", "--absolute-git-dir", cwd=main / "sub")
        self.assertEqual(Path(git_dir), main / ".git" / "modules" / "sub")

    def test_a_move_that_fails_after_relinking_submodules_leaves_every_file_as_it_was(
        self,
    ) -> None:
        app, _, _ = self.submodule_worktrees()
        root, moves, refusals = convert.in_place(app)
        self.fails_moving(convert.Plan(root, None, moves, refusals, worktrees=True))

    def link_relatively(self, worktree: Path) -> None:
        dotgit = worktree / ".git"
        git_dir = dotgit.read_text()[len("gitdir: ") :].strip()
        dotgit.write_text(f"gitdir: {os.path.relpath(git_dir, worktree)}\n")

    def test_a_failed_move_of_a_primary_alone_leaves_every_file_as_it_was(self) -> None:
        folder = self.outside / "project"
        app = self.submodule_app(folder / "app")
        self.link_relatively(self.submodule_worktree(app, "feat/x", folder / "feat/x" / "app"))
        root, moves, refusals = convert.in_place(folder)
        plan = convert.Plan(root, None, moves, refusals)
        self.assertEqual(plan.strays, [])
        self.fails_moving(plan)

    def test_a_failed_move_of_a_primary_renamed_by_hand_leaves_every_file_as_it_was(self) -> None:
        old = self.checkout(self.remote(), self.outside / "app0")
        self.worktree(old, "feat/x", self.outside / "b")
        app = old.rename(self.outside / "app")
        root, moves, refusals = convert.in_place(app)
        self.fails_moving(convert.Plan(root, None, moves, refusals, worktrees=True))

    def test_a_worktree_move_that_cannot_move_back_leaves_git_reading_both_worktrees(self) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        main = ws / "main" / "app"
        stuck, back = (
            self.worktree(main, f"feat/{name}", self.outside / name) for name in ("stuck", "back")
        )
        plan = convert.relay(ws, ws, True, "")

        def failing(primary: Path, worktrees: list[convert.Worktree]) -> list[str]:
            stuck.mkdir()
            return ["stopped"]

        with mock.patch.object(convert, "misplaced", failing):
            with self.assertRaisesRegex(Failure, "stay moved"):
                convert.place(plan.moves, plan.strays, plan.linked)
        target = ws / "feat/stuck" / "app"
        self.assertCountEqual(self.listed(main), [(main, False), (back, False), (target, False)])
        for tree in (back, target):
            self.assertEqual(git("status", "--porcelain", cwd=tree), "")

    def test_a_worktree_with_submodules_moves_into_a_workspace_whose_primary_stands(self) -> None:
        ws = self.submodule_app(self.outside / "ws")
        self.convert(cwd=ws)
        main = ws / "main" / "app"
        beside = self.submodule_worktree(main, "feat/x", self.outside / "app-feature")
        self.link_relatively(beside)
        # A linked worktree of a submodule where nothing moves it or its git dir.
        self.worktree(main / "sub", "topic", self.outside / "sub-topic")
        plan = convert.relay(ws, ws, True, "")
        self.assertEqual([move.moves for move in plan.moves], [False])
        self.fails_moving(plan)
        before = self.submodule_state(beside)
        self.convert("--worktrees", cwd=ws)
        self.assertEqual(self.submodule_state(ws / "feat/x" / "app"), before)

    def borrowing_worktree(self, app: Path, branch: str, lender: Path) -> Path:
        """A worktree of app whose submodule sub borrows its objects from lender."""
        worktree = self.worktree(app, branch, self.outside / f"app {Path(branch).name}")
        allow = ("-c", "protocol.file.allow=always")
        update = ("submodule", "update", "-q", "--init", "--reference", lender, "sub")
        git(*allow, *update, cwd=worktree)
        return worktree

    def alternates(self, checkout: Path) -> Path:
        git_dir = git("rev-parse", "--absolute-git-dir", cwd=checkout)
        return Path(git_dir, "objects", "info", "alternates")

    def test_a_submodule_that_borrows_objects_reads_as_before_after_the_move(self) -> None:
        app = self.submodule_app(self.outside / "app")
        git("config", "submodule.sub.url", f"file://{self.dir / 'sub-work'}", cwd=app)
        moving, standing = app / ".git" / "modules" / "sub", self.dir / "sub-work"
        lenders = {
            "full": moving,
            "partly": moving,
            "within": moving,
            "beyond": standing,
            "outside": standing,
        }
        trees = {
            name: self.borrowing_worktree(app, f"feat/{name}", lender)
            for name, lender in lenders.items()
        }
        git("commit", "-qm", "feat: own", "--allow-empty", cwd=trees["partly"] / "sub")
        for name in ("within", "beyond"):
            alternates = self.alternates(trees[name] / "sub")
            objects = alternates.parent.parent
            alternates.write_text(os.path.relpath(alternates.read_text().strip(), objects) + "\n")

        def state(tree: Path) -> list[str]:
            git("fsck", cwd=tree / "sub")
            args = (("status", "--porcelain"), ("rev-parse", "HEAD"))
            return [git(*each, cwd=tree / "sub") for each in args]

        before = {name: state(tree) for name, tree in trees.items()}
        kept = {name: self.alternates(trees[name] / "sub") for name in ("within", "outside")}
        written = {name: file.read_bytes() for name, file in kept.items()}
        root, moves, refusals = convert.in_place(app)
        self.fails_moving(convert.Plan(root, None, moves, refusals, worktrees=True))
        self.convert("--worktrees", cwd=app)
        for name, expected in before.items():
            with self.subTest(name=name):
                moved = app / "feat" / name / "app"
                self.assertEqual(state(moved), expected)
                if name in written:
                    self.assertEqual(self.alternates(moved / "sub").read_bytes(), written[name])
        beyond = self.alternates(app / "feat/beyond/app" / "sub")
        self.assertFalse(os.path.isabs(beyond.read_text()))

    def test_epc_convert_puts_everything_back_where_git_cannot_read_a_submodule_after_the_move(
        self,
    ) -> None:
        app = self.submodule_app(self.outside / "app")
        git("config", "submodule.sub.url", f"file://{self.dir / 'sub-work'}", cwd=app)
        # The lender borrows in turn, by a path convert does not rewrite.
        deep, lender = app / ".git" / "deep.git", app / ".git" / "lender.git"
        run("git", "clone", "-q", "--bare", self.dir / "sub-work", deep, cwd=self.dir)
        run("git", "clone", "-q", "--bare", "--shared", deep, lender, cwd=self.dir)
        beside = self.borrowing_worktree(app, "feat/x", lender)
        before = self.files()
        stderr = self.refused("--worktrees", cwd=app)
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("moved none", stderr)
        self.assertIn(f"the submodule {beside / 'sub'} ", stderr)
        self.assertEqual(self.files(), before)

    def test_epc_convert_puts_everything_back_where_a_submodules_alternates_path_is_quoted(
        self,
    ) -> None:
        app = self.submodule_app(self.outside / "app")
        git("config", "submodule.sub.url", f"file://{self.dir / 'sub-work'}", cwd=app)
        beside = self.borrowing_worktree(app, "feat/x", app / ".git" / "modules" / "sub")
        alternates = self.alternates(beside / "sub")
        alternates.write_text(f'"{alternates.read_text().strip()}"\n')
        before = self.files()
        stderr = self.refused("--worktrees", cwd=app)
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn(str(alternates), stderr)
        self.assertEqual(self.files(), before)

    def test_epc_convert_refuses_a_linked_worktree_of_a_submodule_whose_git_dir_moves(self) -> None:
        app = self.submodule_app(self.outside / "app")
        beside = self.submodule_worktree(app, "feat/x", self.outside / "app-feature")
        linked = [
            self.worktree(superproject / "sub", "topic", self.outside / f"{name}-topic")
            for name, superproject in (("primary", app), ("worktree", beside))
        ]
        before = snapshot(self.outside)
        stderr = self.refused("--worktrees", cwd=app)
        removes = [f"git -C {path} worktree remove {path}" for path in linked]
        for remove in removes:
            self.assertIn(f"run `{remove}`", stderr)
        self.assertEqual(snapshot(self.outside), before)
        for remove in removes:
            run(*shlex.split(remove), cwd=self.dir)
        self.convert("--worktrees", cwd=app)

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
            f"epc: by hand: the remote upstream of app names {relative}, relative to {app}; run {fix}\n",
            out,
        )
        self.assertNotIn("the remote origin", out)
        self.assertNotIn("the remote mirror", out)
        self.assertEqual(self.config(app)["repos"]["app"]["remotes"]["upstream"], relative)
        run("sh", "-c", fix, cwd=self.dir)
        git("fetch", "-q", "upstream", cwd=app / "main" / "app")

    def test_epc_convert_records_each_remote_of_the_checkout_without_a_user_part(self) -> None:
        remote, upstream = self.remote(), self.remote(name="upstream")
        app = self.checkout(remote, self.outside / "app")
        git("remote", "add", "upstream", upstream, cwd=app)
        git("remote", "add", "mirror", "https://alice:s3cret@example.invalid/app.git", cwd=app)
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

    def test_epc_convert_of_a_checkout_holding_bin_epc_and_no_version_pins_the_running_release(
        self,
    ) -> None:
        remote = self.remote({"check": "true"}, name="kit", files={"bin/epc": STUB})
        kit = self.checkout(remote, self.outside / "kit")
        self.convert(cwd=kit)
        self.assertEqual(
            {k: v for k, v in self.config(kit).items() if k != "repos"},
            {"version": "v0.10.0"},
        )

    def test_the_release_that_a_repo_or_its_workspace_pins_runs_epc_convert_with_its_arguments(
        self,
    ) -> None:
        self.convert(cwd=self.checkout(self.pinned(), self.outside / "ws"))
        path = self.outside / "ws" / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "version": "v0.9.0", "x": 1}))
        older = self.remote({"version": "v0.9.0", "other": 1}, name="older")
        alone = self.checkout(older, self.outside / "alone")
        join = self.checkout(self.remote(name="plain"), self.outside / "join")
        before = snapshot(self.outside)
        for args, cwd in (
            ((), alone),
            (("--worktrees", "--dry-run"), alone),
            ((str(join), "--dir", "ws"), self.outside),
            ((), self.outside / "ws"),
        ):
            for epc in (EPC, CHECKOUT_EPC):
                with self.subTest(args=args, cwd=cwd.name, epc=epc):
                    result = run(epc, "convert", *args, cwd=cwd, env=self.env)
                    said = " ".join(("v0.9.0 convert", *args))
                    self.assertEqual((result.stdout, result.stderr), (f"{said}\n", ""))
                    self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_leaves_the_workspace_of_the_release_that_is_pinned(self) -> None:
        self.env["EPICYCLE_INDEX"] = (self.dir / "absent.json").as_uri()
        for version in ("v0.9.5", "v0.11.0"):
            other_release(EPC, self.dir / "cache", version)
            remote = self.remote({"version": version, "other": 1}, name=version)
            ws = self.checkout(remote, self.outside / version)
            with self.subTest(version):
                self.convert(cwd=ws)
                self.assertEqual(self.config(ws)["version"], version)
                self.assertIn(f"Written by {version}.", (ws / "AGENTS.md").read_text())
            with self.subTest(version, into="the workspace"):
                config = {**self.config(ws), "other": "x"}
                (ws / "epicycle.json").write_text(json.dumps(config))
                name = f"plain-{version}"
                joining = self.checkout(self.remote(name=name), self.outside / name)
                self.convert(joining, "--dir", ws, cwd=self.outside)
                self.assertEqual(sorted(self.config(ws)["repos"]), sorted([name, version]))
                self.assertIn(f"Written by {version}.", (ws / "AGENTS.md").read_text())

    def test_epc_convert_by_a_pin_of_a_release_nobody_has_changes_nothing_and_names_the_fix(
        self,
    ) -> None:
        lost = self.checkout(self.remote({"version": "v0.7.0"}), self.outside / "lost")
        before = snapshot(self.outside)
        said = self.refused(cwd=lost)
        self.assertRegex(said, r"\Aepc convert: [^\n]*v0\.7\.0[^\n]*`version`[^\n]* app [^\n]*\n\Z")
        self.assertEqual(snapshot(self.outside), before)

    def test_a_checkout_whose_newer_release_reads_its_config_joins_no_older_workspace(self) -> None:
        ws = self.checkout(self.pinned(), self.outside / "ws")
        self.convert(cwd=ws)
        ahead = self.remote({"version": "v0.11.0", "other": 1}, name="ahead")
        joining = self.checkout(ahead, self.outside / "joining")
        before = snapshot(self.outside)
        said = self.refused(joining, "--dir", ws, cwd=self.outside)
        self.assertIn(f"run `epc update v0.11.0` in {ws}, then convert", said)
        self.assertEqual(snapshot(self.outside), before)

    def test_a_workspace_that_holds_a_repo_of_an_unread_newer_release_takes_no_checkout(
        self,
    ) -> None:
        ws = self.checkout(self.pinned(), self.outside / "ws")
        self.convert(cwd=ws)
        (ws / "main" / "app" / "epicycle.json").write_text('{"version": "v0.11.0", "other": 1}')
        joining = self.checkout(self.remote(name="plain"), self.outside / "joining")
        before = snapshot(self.outside)
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags):
                result = self.run_convert(joining, "--dir", ws, *flags, cwd=self.outside)
                self.assertEqual(result.returncode, 1, result.stdout)
                said = result.stdout + result.stderr
                self.assertIn(f"run `epc update v0.11.0` in {ws}, then convert", said)
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_by_an_epc_of_a_checkout_refuses_to_pin_itself_and_names_kit(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        before = snapshot(app)
        result = run(CHECKOUT_EPC, "convert", cwd=app, env=self.env, check=False)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("run `epc --kit <version> convert`\n", result.stderr)
        self.assertEqual(snapshot(app), before)

    def test_epc_convert_writes_the_kits_hooks_beside_the_repos_own_and_leaves_those(self) -> None:
        own = "#!/bin/sh\necho own\n"
        for name, remote in (("pinned", self.pinned("pinned")), ("plain", self.remote())):
            with self.subTest(name):
                app = self.checkout(remote, self.outside / name)
                git("config", "--local", "core.hooksPath", ".githooks", cwd=app)
                hooks_dir = app / ".git" / "hooks"
                for sample in hooks_dir.iterdir():
                    sample.unlink()
                (hooks_dir / "pre-commit").write_text(own)
                self.convert(cwd=app)
                (main,) = (app / "main").iterdir()
                self.assertEqual(git("config", "--local", "core.hooksPath", cwd=main), ".githooks")
                self.assertEqual([p.name for p in self.hooks_dir(main).iterdir()], ["pre-commit"])
                self.assertEqual((self.hooks_dir(main) / "pre-commit").read_text(), own)
                self.assertEqual(hooks.problems(main), [])
        self.assertEqual(
            {k: v for k, v in self.config(app).items() if k != "repos"},
            {"version": "v0.10.0"},
        )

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
            f"the worktree {locked} is locked (on a drive); wait until its holder ends, or the user "
            f"unlocks it with `git -C {app} worktree unlock {locked}`; then convert",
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
            f"epc: by hand: the feature {branch} of app: base {base}, start {start[:12]}; run "
            f"`git -C {main} config branch.{branch}.epicycleBase {base} && "
            f"git -C {main} config branch.{branch}.epicycleStart {start}`\n"
        )

    def start_line(self, main: Path, branch: str, start: str) -> str:
        return (
            f"epc: by hand: the feature {branch} of app: start {start[:12]}; run "
            f"`git -C {main} config branch.{branch}.epicycleStart {start}`\n"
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
        self.assertIn(self.start_line(main, "feat/a", start_a), out)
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

    def test_a_feature_on_the_default_base_goes_at_the_sync_after_its_merge_once_its_start_is_set(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        (first, _), _ = self.features(app)
        out = self.convert("--worktrees", cwd=app).stdout
        command = re.search(r"`(git [^`]*feat/a\.epicycleStart [^`]*)`", out)
        assert command is not None, out
        run("sh", "-c", command[1], cwd=self.dir)
        feature = app / "feat/a" / "app"
        git("push", "-q", "-u", "origin", "feat/a", cwd=feature)
        git("push", "-q", "origin", "feat/a:main", cwd=feature)
        run(EPC, "sync", cwd=app, env=self.env)
        self.assertFalse(feature.exists())

    def test_epc_convert_on_a_work_branch_without_origin_head_prints_that_branch_as_a_base(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git("switch", "-q", "-c", "work", cwd=app)
        (app / "work.txt").write_text("work\n")
        git("add", "work.txt", cwd=app)
        git("commit", "-qm", "feat: work", cwd=app)
        git("remote", "set-head", "origin", "-d", cwd=app)
        self.worktree(app, "feat/c", self.outside / "app-c")
        out = self.convert("--worktrees", "--dry-run", cwd=app).stdout
        main = app / "main" / "app"
        start = git("rev-parse", "work", cwd=app)
        self.assertIn(self.base_line(main, "feat/c", "work", start), out)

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
                    f"out of the workspace, then run `epc convert <its new path> --dir {ws}`\n",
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
        self.assertIn(self.start_line(main, "feat/a", start_a), out)
        self.assertIn(self.base_line(main, "feat/b", "feat/a", start_b), out)
        self.assertTrue(out.endswith("epc: a dry run: changed nothing\n"), out)
        self.assertEqual(snapshot(self.outside), before)
        git("remote", "set-head", "origin", "-d", cwd=app)
        out = self.convert("--worktrees", "--dry-run", cwd=app).stdout
        self.assertIn(self.start_line(main, "feat/a", start_a), out)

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
