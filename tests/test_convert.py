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

from hoststub import HostStub
from kit import ENV
from kit import SETUP
from kit import Snapshot
from kit import Unstamped
from kit import follow
from kit import git
from kit import overtaken
from kit import release_epc
from kit import run
from kit import snapshot
from kit import unstamped

from epicycle import convert
from epicycle import git as kit_git
from epicycle import hooks
from epicycle import launcher
from epicycle import provider
from epicycle import work
from epicycle.convert import Plan
from epicycle.git import Failure
from epicycle.workspace import spec

# The harness files a workspace of the fixture kit holds at its root (lib/epicycle/harness.py).
HARNESS = [
    ".claude",
    ".gitignore",
    ".ignore",
    "AGENTS.md",
    "CLAUDE.md",
]


# setUpModule's folder, and release_epc's epc.
TMP: Path
EPC: Path


def setUpModule() -> None:
    global TMP, EPC
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-convert-test.")).resolve()
    EPC = release_epc(TMP)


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
            KIT_TEST_LOG=str(self.log),
        )
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        # A Plan made in this process runs as the release too.
        for patch in (
            mock.patch.object(launcher, "KIT", EPC.parent.parent),
            mock.patch.dict(os.environ, EPICYCLE_CACHE=self.env["EPICYCLE_CACHE"]),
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

    def configured(self, name: str = "app") -> Path:
        return self.remote(
            {
                "minimum_version": "v0.10.0",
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
        remote = self.configured()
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
            },
        )
        self.assertFalse(self.log.exists())

    def test_epc_convert_sets_remote_origin_gh_resolved_in_a_checkout_with_a_second_remote(
        self,
    ) -> None:
        app = self.checkout(self.configured(), self.outside / "app")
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
            f"`git -C {main} config branch.topic.epicycleStart {start}`, then "
            f"`git -C {main} switch main`, then "
            f"`cd {app} && epc feature start topic`\n",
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

    def test_epc_convert_whose_folders_agents_md_is_refused_names_it(self) -> None:
        folder = self.outside / "proj"
        folder.mkdir()
        self.checkout(self.configured(), folder / "app")
        (folder / "AGENTS.md").symlink_to("app/README.md")
        self.assertIn("the harness: the workspace's AGENTS.md ", self.refused(cwd=folder))

    def test_the_plan_names_the_agent_settings_a_repo_has_and_no_others(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        self.assertNotIn("what the workspace needs", self.convert("--dry-run", cwd=app).stdout)
        for name in (".mcp.json", ".claude/settings.json", ".claude/skills/own/SKILL.md"):
            path = app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
        out = self.convert("--dry-run", cwd=app).stdout
        (line,) = [t for t in out.splitlines() if "what the workspace needs" in t]
        for value in ("app's", ".mcp.json", ".claude/settings.json", "settings.local.json"):
            self.assertIn(value, line)
        self.assertNotIn("skills", line)

    def test_epc_convert_runs_no_setup_and_leaves_an_ignored_file_as_it_was(self) -> None:
        config = {"checkout": {"setup": "cp .env.example .env"}}
        app = self.checkout(self.remote(config), self.outside / "app")
        (app / ".env.example").write_text("API=\n")
        (app / ".env").write_text("SECRET=real\n")
        self.convert(cwd=app)
        self.assertEqual((app / "main" / "app" / ".env").read_text(), "SECRET=real\n")

    def test_epc_convert_refuses_a_checkout_that_needs_a_newer_epc_before_anything_moves(
        self,
    ) -> None:
        config = {"minimum_version": "v0.11.0", "other": 1}
        app = self.checkout(self.remote(config), self.outside / "app")
        before = snapshot(self.outside)
        stderr = self.refused(cwd=app)
        self.assertRegex(stderr, r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`")
        self.assertNotIn("other", stderr)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_beside_a_folder_it_cannot_write_refuses_naming_it_before_anything_moves(
        self,
    ) -> None:
        folder = self.outside / "locked"
        folder.mkdir()
        app = self.checkout(self.configured(), folder / "app")
        before = snapshot(self.outside)
        writable = self.unwritable(folder)
        stderr = self.refused(cwd=app)
        self.assertRegex(stderr, rf"\Aepc convert: cannot move the checkouts.*{folder}.*\n\Z")
        writable()
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_turns_a_folder_of_checkouts_into_a_several_repo_workspace(self) -> None:
        folder = self.outside / "project"
        folder.mkdir()
        app_remote, lib_remote = self.configured(), self.configured(name="lib")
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

    def test_the_command_a_refused_convert_names_keeps_its_paths_and_dir(self) -> None:
        src = self.outside / "my src"
        for name in ("a", "b", "other"):
            self.checkout(self.remote(name=name), src / name)
        git("bisect", "start", cwd=src / "a")
        (command,) = commands(self.refused("a", "b", "--dir", "../ws", cwd=src))
        self.assertEqual(shlex.split(command), ["epc", "convert", "a", "b", "--dir", "../ws"])
        git("bisect", "reset", cwd=src / "a")
        self.convert(*shlex.split(command)[2:], cwd=src)
        self.assertEqual([p.name for p in src.iterdir()], ["other"])

    def test_the_commands_an_interrupted_join_names_list_the_checkout_and_sync_it(self) -> None:
        ws = self.checkout(self.remote(), self.outside / "my ws")
        self.convert(cwd=ws)
        late = self.checkout(self.configured(name="late"), self.outside / "late")
        specs = [spec(str(late), url=False)]
        plan = convert.Plan(*convert.joined(specs, ws, self.outside, "epc convert"), "epc convert")
        self.assertEqual(plan.refusals, [])
        with mock.patch.object(convert.Plan, "move", autospec=True) as move:

            def interrupted(plan: convert.Plan) -> None:
                convert.place(plan.moves, plan.linked, plan.rerun)
                plan.placed = True
                raise KeyboardInterrupt

            move.side_effect = interrupted
            with self.assertRaises(Failure) as raised:
                plan.run()
        entries, *ran = re.findall(r"`([^`]*)`", str(raised.exception).replace("`repos`", "repos"))
        data = self.config(ws)
        data["repos"].update(json.loads(entries))
        (ws / "epicycle.json").write_text(json.dumps(data))
        self.assertEqual(ran, ["epc sync"])
        run(sys.executable, "-B", EPC, "sync", cwd=ws, env=self.env)
        self.assertIn("@main/late/", (ws / "AGENTS.md").read_text())

    def test_epc_convert_of_a_folder_holding_a_checkout_named_main_whose_tree_holds_a_sibling_s_name_places_both(
        self,
    ) -> None:
        folder = self.outside / "project"
        main = self.checkout(self.remote(files={"lib/notes.txt": Path(__file__)}), folder / "main")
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
        twins, taken = self.refused("project", cwd=self.outside).splitlines()
        for value in (folder / "app", folder / "main" / "app", "`epc convert <name>=<path>`"):
            self.assertIn(str(value), twins)
        self.assertIn(str(folder / "main" / "app"), taken)
        self.assertIn("`epc convert project`", taken)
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
        before = snapshot(self.outside)
        for args, cwd in ((("home/projects",), self.outside), ((), folder)):
            with self.subTest(args=args):
                refused = self.refused(*args, cwd=cwd)
                for value in (
                    "app, lib",
                    f"`epc convert {home}`",
                    f"`GIT_CEILING_DIRECTORIES={home} epc convert {folder}`",
                ):
                    self.assertIn(value, refused)
                self.assertEqual(snapshot(self.outside), before)
        with self.subTest("the checkout is the home folder, which is never converted"):
            env = dict(self.env, HOME=str(home))
            git("remote", "add", "origin", str(self.remote(name="dots")), cwd=home)
            said = self.run_convert(cwd=folder, env=env).stderr
            self.assertIn(f"`GIT_CEILING_DIRECTORIES={home} epc convert {folder}`", said)
            self.assertNotIn(f"`epc convert {home}`", said)
            plain = home / "plain"
            plain.mkdir()
            said = self.run_convert(cwd=plain, env=env).stderr
            (command,) = re.findall(r"`([^`]+)`", said)
            ceiling, _, *args = shlex.split(
                command.replace("<url>", str(self.remote(name="web"))).replace(
                    f"<a new folder in {plain}>", str(plain / "ws")
                )
            )
            name, _, value = ceiling.partition("=")
            run(sys.executable, "-B", EPC, *args, cwd=plain, env=dict(env, **{name: value}))
            self.assertTrue((plain / "ws" / "main" / "web" / ".git").is_dir())
            # A separate git dir makes home's .git a file: still the checkout that is home.
            git("init", "-q", "--separate-git-dir", str(self.outside / "dots.git"), cwd=home)
            shutil.rmtree(plain / "ws")
            said = self.run_convert(cwd=plain, env=env).stderr
            self.assertIn(f"`GIT_CEILING_DIRECTORIES={home} epc clone <url> --dir", said)
            (home / ".git").unlink()
            (self.outside / "dots.git").rename(home / ".git")
            solo = self.checkout(self.remote(name="solo"), self.outside / "solo")
            said = self.run_convert(solo, "--dir", plain / "ws", cwd=self.outside, env=env).stderr
            (command,) = re.findall(r"`([^`]+)`", said)
            ceiling, _, *args = shlex.split(command)
            name, _, value = ceiling.partition("=")
            run(sys.executable, "-B", EPC, *args, cwd=self.outside, env=dict(env, **{name: value}))
            self.assertTrue((plain / "ws" / "main" / "solo" / ".git").is_dir())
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
                self.assertIn(f"{checkout} ", refused)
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
                command = commands(refused)[0]
                new = self.dir / f"{folder.name}-tree"
                run(*shlex.split(command.replace("<new path>", str(new))), cwd=self.dir)
                out = self.convert(cwd=folder).stdout
                self.assertTrue((folder / "main" / "lib" / ".git").is_dir(), out)

    def follow(self, refused: str, cwd: Path, values: Mapping[str, object]) -> Path:
        """Runs the commands of the refusal refused as printed, each <…> filled from
        values, a list with each of its items, from cwd and then from the workspace folder a
        command builds, which it returns."""

        def fill(found: re.Match[str]) -> str:
            value = values[found[0]]
            return shlex.join(map(str, value if isinstance(value, list) else [value]))

        for command in commands(refused):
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

    def test_epc_convert_refuses_a_clone_borrowing_from_one_it_would_move_until_it_is_repacked(
        self,
    ) -> None:
        folder = self.outside / "project"
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        remote = self.remote()
        app = folder / "app"
        run("git", "clone", "-q", "--reference", lib, remote, app, cwd=self.dir)
        before = snapshot(folder)
        refused = self.refused(cwd=folder)
        self.assertEqual(snapshot(folder), before)
        alternates = self.alternates(app)
        self.assertIn(str(alternates), refused)
        (repack,) = [command for command in commands(refused) if command.startswith("git ")]
        run("sh", "-c", repack, cwd=self.outside)
        self.assertFalse(alternates.exists())
        self.convert(cwd=folder)
        git("fsck", cwd=folder / "main" / "app")

    def test_a_borrowing_checkout_is_refused_only_where_the_move_changes_the_folder_it_names(
        self,
    ) -> None:
        root = self.outside.resolve()
        moving, standing = root / "lib", root / "mirror"
        for checkout in (moving, standing):
            (checkout / ".git" / "objects").mkdir(parents=True)
        borrower = root / "app"
        objects = borrower / ".git" / "objects"
        (objects / "info").mkdir(parents=True)
        both = [
            convert.Move("lib", moving, root / "main" / "lib"),
            convert.Move("app", borrower, root / "main" / "app"),
        ]
        alone = both[:1]
        for case, store, relative, moves, refused in (
            ("absolute, to one that moves", moving, False, alone, True),
            ("absolute, to one that stays", standing, False, both, False),
            ("relative, both moving alike", moving, True, both, False),
            ("relative, to one that stays", standing, True, both, True),
            ("relative, the borrower staying", moving, True, alone, True),
            ("quoted", standing, None, alone, True),
        ):
            with self.subTest(case):
                line = str(store / ".git" / "objects")
                if relative is None:
                    line = f'"{line}"'
                elif relative:
                    line = os.path.relpath(line, objects)
                (objects / "info" / "alternates").write_text(f"{line}\n")
                found = convert.borrower_refusals(moves, [borrower], "epc convert")
                self.assertEqual(bool(found), refused, list(map(str, found)))

    def test_epc_convert_refuses_a_clone_that_a_listed_checkouts_submodule_borrows_from(
        self,
    ) -> None:
        app = self.submodule_app(self.outside / "app")
        self.convert("app", "--dir", "ws", cwd=self.outside)
        ws = self.outside / "ws"
        lender = self.checkout(self.dir / "sub.git", self.outside / "lender")
        app = ws / "main" / "app"
        git("submodule", "deinit", "-q", "-f", "sub", cwd=app)
        shutil.rmtree(app / ".git" / "modules" / "sub")
        allow = ("-c", "protocol.file.allow=always")
        git(*allow, "submodule", "update", "-q", "--init", "--reference", lender, "sub", cwd=app)
        alternates = self.alternates(app / "sub")
        refused = self.refused("lender", "--dir", "ws", cwd=self.outside)
        self.assertTrue((lender / ".git").is_dir())
        self.assertIn(str(alternates), refused)
        (repack,) = [command for command in commands(refused) if command.startswith("git ")]
        checkout = (app / "sub").rename(self.outside / "sub")
        run("sh", "-c", repack, cwd=self.outside)
        self.assertFalse(alternates.exists())
        checkout.rename(app / "sub")
        self.convert("lender", "--dir", "ws", cwd=self.outside)
        git("fsck", cwd=app / "sub")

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

    def test_an_unlisted_clone_is_refused_naming_the_epc_repo_add_that_lists_it(self) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        extra = self.checkout(self.remote(name="lib"), ws / "main" / "extra")
        secret = "https://alice:s3cret@github.com/acme/extra.git"
        command = f"`epc repo add extra={self.dir / 'lib.git'}`"
        for origin, named in (
            (None, command),
            (secret, "`epc repo add https://github.com/acme/extra.git`"),
        ):
            if origin:
                git("remote", "set-url", "origin", origin, cwd=extra)
            for args, cwd in (
                ((), extra),
                (("main/extra",), ws),
                ((extra, "--dir", ws), self.outside),
            ):
                with self.subTest(named=named, args=args):
                    before = snapshot(self.outside)
                    refused = self.refused(*args, cwd=cwd)
                    self.assertEqual(snapshot(self.outside), before)
                    self.assertIn(named, refused)
                    self.assertNotIn("s3cret", refused)

    def test_a_new_clone_of_a_repo_another_workspace_holds_converts_and_leaves_that_one_whole(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        listed = ws / "main" / "app"
        new = self.outside / "new"
        refused = self.refused(listed, "--dir", new, cwd=self.outside)
        self.assertIn(str(listed), refused)
        self.assertIn(f"outside {ws}", refused)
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
        self.assertIn(str(ws), held)
        self.assertIn(f"<name>={other}", held)
        self.assertIn("'-x'", nameless)
        self.assertIn(f"`epc convert <name>=<path> --dir {ws}`", nameless)

    def test_the_command_for_a_linked_worktree_of_a_workspace_quotes_its_folder(self) -> None:
        ws = self.checkout(self.remote(), self.outside / "my ws")
        self.convert(cwd=ws)
        tree = self.worktree(ws / "main" / "app", "feat/x", self.outside / "tree")
        self.assertEqual(
            commands(self.refused(tree, "--dir", "new", cwd=self.outside)),
            [f"epc convert --dry-run {shlex.quote(str(ws))}"],
        )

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
                self.assertIn(f"{bare} is a bare repo", line)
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
        self.assertIn("'my app', which is not a repo name", refused)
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
        self.assertIn("'my app'", refused)
        self.follow(refused, app, {"<name>": "app", "<path>": app})
        self.assertBuilt(app, app=("main",))

    def test_epc_convert_lists_one_relative_origin_of_two_repos_as_two_paths(self) -> None:
        checkouts = []
        for parent, name in (("a", "x"), ("b", "y")):
            checkout = self.checkout(self.remote(name=name), self.outside / parent / name)
            git("remote", "set-url", "origin", "../o.git", cwd=checkout)
            checkouts.append(checkout)
        ws = self.outside / "ws"
        self.convert(*(f"{c.name}={c}" for c in checkouts), "--dir", ws, cwd=self.outside)
        origins = [entry["remotes"]["origin"] for entry in self.config(ws)["repos"].values()]
        self.assertEqual(origins, [str(c.parent / "o.git") for c in checkouts])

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
                self.assertIn(str(named), self.refused(*args, cwd=cwd))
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
        cases = (
            (("app", "--dir", "full"), (self.outside / "full" / "main" / "app",)),
            (("app", "--dir", "ws/new"), (ws / "new", ws)),
            (("app", "--dir", "two/app/new"), (other / "new", other)),
            (("named/lib", "--dir", "ws"), (ws, named_lib)),
            (("ws/main/lib", "--dir", "out"), (ws / "main" / "lib", ws)),
            (("app", "two/app", "--dir", "out"), (app, other)),
        )
        before = snapshot(self.outside)
        for args, named in cases:
            with self.subTest(args=args):
                refused = self.refused(*args, cwd=self.outside)
                for value in named:
                    self.assertIn(str(value), refused)
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refuses_a_checkout_where_the_name_it_parks_it_at_exists(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        parked = self.outside / ".app.epicycle-move"
        parked.write_text("held\n")
        before = snapshot(self.outside)
        self.assertIn(str(parked), self.refused(cwd=app))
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
            ((), tree, (tree, clone)),
            (("clone.git", "--dir", "ws"), self.outside, (clone,)),
            (("tree", "--dir", "ws"), self.outside, (tree, clone)),
            ((), folder, (held, held / ".git")),
        ):
            with self.subTest(args=args, cwd=cwd.name):
                refused = self.refused(*args, cwd=cwd)
                for value in (*named, "git -C main/<the name that prints> fetch"):
                    self.assertIn(str(value), refused)
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_writes_the_login_of_gh_into_the_config_it_makes(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        tools = self.dir / "tools"
        tools.mkdir()
        with HostStub() as host:
            host.cli(tools)
            path = f"{tools}{os.pathsep}{self.env['PATH']}"
            said = self.convert(cwd=app, env=dict(self.env, **host.env(), PATH=path)).stdout
        self.assertEqual(self.config(app)["user"], "alice")
        (line,) = [line for line in said.splitlines() if "alice" in line]
        self.assertIn(str(app / "epicycle.json"), line)

    def test_an_interrupt_while_convert_reads_the_login_leaves_the_clone_where_it_was(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(provider.GitHub, "token", side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(KeyboardInterrupt):
                convert.convert([str(app)])
        self.assertEqual([p.name for p in self.outside.iterdir()], ["app"])
        self.assertTrue((app / ".git").is_dir())
        self.assertFalse((app / "epicycle.json").exists())

    def test_an_interrupted_convert_names_that_it_moved_none(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        root, moves, refusals = convert.in_place(app, "epc convert")
        plan = convert.Plan(root, None, moves, refusals, "epc convert")
        with (
            mock.patch.object(convert, "place", side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(Failure) as raised:
                plan.run()
        self.assertRegex(str(raised.exception), "^interrupted")
        self.assertNotIn("epc ", str(raised.exception))

    def test_a_signal_held_to_the_end_of_converts_moves_stops_the_run_naming_the_rerun(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.worktree(app, "feat/x", self.outside / "app-x")
        root, moves, refusals = convert.in_place(app, "epc convert")
        plan = convert.Plan(root, None, moves, refusals, "epc convert")
        place, handler = convert.place, signal.getsignal(signal.SIGTERM)

        def signalled(
            moves: list[convert.Move], linked: dict[str, list[convert.Linked]], rerun: str
        ) -> None:
            place(moves, linked, rerun)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(convert, "place", side_effect=signalled),
        ):
            with self.assertRaises(Failure) as raised:
                plan.run()
        for value in (app / "main" / "app", f"run `epc convert {app}`, then `epc sync`"):
            self.assertIn(str(value), str(raised.exception))
        self.assertEqual(git("branch", "--show-current", cwd=beside), "feat/x")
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
            self.worktree(app, "feat/y", app / "trees" / "inner")
            (app / "README.md").write_text("# staged\n")
            git("add", "README.md", cwd=app)
            before = state(proj)
            at = 0
            while True:
                at += 1
                root, moves, refusals = convert.in_place(app, "epc convert")
                plan = convert.Plan(root, None, moves, refusals, "epc convert")
                self.assertEqual(plan.refusals, [])
                stand_ins = stop([], at)
                with contextlib.ExitStack() as stack:
                    stack.enter_context(
                        mock.patch.object(convert.os, "rename", stand_ins["rename"])
                    )
                    if "run" in stand_ins:
                        stack.enter_context(mock.patch.object(subprocess, "run", stand_ins["run"]))
                    try:
                        convert.place(plan.moves, plan.linked, "epc convert")
                    except raised as error:
                        if raised is Failure:
                            self.assertTrue(
                                str(error).startswith("cannot move the checkouts"),
                                error,
                            )
                    else:
                        break
                self.assertEqual(state(proj), before, f"{stop.__name__} at {at}")
            self.assertGreater(at, 2)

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
        app_remote, lib_remote = self.configured(), self.configured(name="lib")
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

    def test_epc_convert_dir_at_an_existing_workspace_adds_the_checkouts_to_it(self) -> None:
        ws = self.checkout(self.configured(), self.outside / "ws")
        self.convert(cwd=ws)
        lib_remote = self.configured(name="lib")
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
            },
        )
        before = snapshot(self.outside)
        self.convert("ws/main/lib", "--dir", "ws", cwd=self.outside)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_refused_by_the_workspaces_config_or_lock_moves_no_checkout(self) -> None:
        ws = self.checkout(self.configured(), self.outside / "ws")
        self.convert(cwd=ws)
        lib_remote = self.configured(name="lib")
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
        lib = self.checkout(self.configured(name="lib"), self.outside / "elsewhere" / "lib")
        before = snapshot(lib)
        theirs = json.dumps({"repos": {}})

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
        app = self.checkout(self.configured(), folder / "app")
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        beside = self.outside / "lib-feature"
        self.worktree(lib, "feat/beside", beside)
        git("bisect", "start", cwd=lib)
        before = snapshot(self.outside)
        result = self.run_convert("app", "lib", "--dry-run", cwd=folder)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        out = result.stdout
        self.assertIn(f"epc: {folder} becomes the workspace\n", out)
        self.assertIn(f"epc: move {app} to {folder / 'main' / 'app'}\n", out)
        self.assertIn(f"epc: move {lib} to {folder / 'main' / 'lib'}\n", out)
        (line,) = [t for t in out.splitlines() if "bisect" in t]
        self.assertIn(f"epc: refused: {lib} ", line)
        self.assertIn("`epc convert app lib`", line)
        self.assertIn(f"to bring in {beside}, run ", out)
        self.assertIn("update paths to the old checkouts", out)
        self.assertNotIn("open sessions", out)
        self.assertEqual(
            result.stderr,
            "epc convert: the dry run changed nothing; 1 refused\n",
        )
        self.assertEqual(snapshot(self.outside), before)
        git("bisect", "reset", cwd=lib)
        before = snapshot(self.outside)
        out = self.convert(
            "--dry-run",
            cwd=app,
        ).stdout
        self.assertIn(f"epc: move {app} to {app / 'main' / 'app'}\n", out)
        self.assertIn("dry run", out.splitlines()[-1])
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
        result = self.run_convert("app", "lib", "--dry-run", cwd=folder)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        (line,) = [t for t in result.stdout.splitlines() if "refused: " in t]
        (said,) = self.refused("app", "lib", cwd=folder).splitlines()
        for refused in (line, said):
            self.assertIn(f"{main} ", refused)
            self.assertIn(f"`epc convert <path>... {main}`", refused)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_names_every_refusal_of_checkouts_it_cannot_place(self) -> None:
        lib = self.checkout(self.remote(name="lib"), self.outside / "two" / "lib")
        app = self.checkout(self.remote(name="web"), self.outside / "three" / "web")
        missing = self.outside / "absent"
        before = snapshot(self.outside)
        result = self.run_convert(str(lib), str(app), str(missing), "--dry-run", cwd=self.outside)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("epc: the workspace's folder is unknown\n", result.stdout)
        absent, apart = [t for t in result.stdout.splitlines() if "refused: " in t]
        self.assertIn(str(missing), absent)
        for value in (self.outside / "three", self.outside / "two", "`--dir`"):
            self.assertIn(str(value), apart)
        self.assertEqual(
            result.stderr,
            "epc convert: the dry run changed nothing; 2 refused\n",
        )
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_dry_run_of_a_checkout_without_an_origin_names_that_refusal_alone(
        self,
    ) -> None:
        app = self.checkout(self.configured(), self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        result = self.run_convert("--dry-run", cwd=app)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            f"epc: refused: {app} has no origin; run `git -C {app} remote add origin <url>`\n",
            result.stdout,
        )
        self.assertNotIn("no repos", result.stdout)
        self.assertEqual(
            result.stderr,
            "epc convert: the dry run changed nothing; 1 refused\n",
        )

    def test_epc_convert_of_several_checkouts_takes_a_plain_main_folder_and_refuses_a_main_file(
        self,
    ) -> None:
        folder = self.outside / "project"
        self.checkout(self.remote(), folder / "app")
        self.checkout(self.remote(name="lib"), folder / "lib")
        (folder / "main").write_text("a file\n")
        refused = self.refused("app", "lib", cwd=folder)
        self.assertIn(f"{folder / 'main'} ", refused)
        self.assertIn("`epc convert app lib`", refused)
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
        (label,) = journal.rollback()
        self.assertIn(f"{app} ", label)
        self.assertIn(str(moved), label)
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
                convert.place([convert.Move("app", app, app / "main" / "app")], {}, "epc convert")
        for value in ("No space left on device", f"{app} ", parked):
            self.assertIn(str(value), str(raised.exception))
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
        refused = self.refused(cwd=app)
        for value in (f"{app} ", "rebase", "`epc convert`"):
            self.assertIn(value, refused)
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

    def test_epc_convert_keeps_a_worktree_beside_and_one_inside_the_clone_with_submodules_working(
        self,
    ) -> None:
        app, beside, inside = self.submodule_worktrees()
        self.worktree(app, "feat/empty", self.outside / "empty")
        before = [self.submodule_state(worktree) for worktree in (beside, inside)]
        out = self.convert(cwd=app).stdout
        kept = [beside, app / "main" / "app" / "trees" / "inner"]
        self.assertEqual([self.submodule_state(worktree) for worktree in kept], before)
        for worktree, branch in zip(kept, ("feat/beside", "feat/inner"), strict=True):
            (line,) = [t for t in out.splitlines() if str(worktree) in t]
            start = (sys.executable, "-B", EPC, "feature", "start", branch)
            refused = run(*start, cwd=app, env=self.env, check=False).stderr
            for text in (line, refused):
                self.assertIn(f"{worktree}", text)
                self.assertIn("submodules", text)
                self.assertNotIn("`", text)
        # git moves one whose submodules are not checked out.
        self.follow_steps(out)
        self.assertTrue((app / "feat/empty" / "app" / ".git").is_file())

    def files(self) -> dict[str, tuple[str | bytes | None, int]]:
        tree = snapshot(self.outside).items()
        return {path: (content, mode) for path, (content, mode, _) in tree}

    def fails_moving(self, plan: Plan) -> None:
        """Stops the moves of plan after the relinks, and asserts that every file is as it was."""

        def failing(moves: list[convert.Move], rerun: str) -> NoReturn:
            for tree in (tree for trees in plan.linked.values() for tree in trees):
                git("status", "--porcelain", cwd=tree.source)
            raise Failure("stopped")

        self.assertEqual(plan.refusals, [])
        before = self.files()
        with mock.patch.object(convert.Submodule, "check", side_effect=failing):
            with self.assertRaisesRegex(Failure, "cannot move the checkouts.*stopped"):
                convert.place(plan.moves, plan.linked, "epc convert")
        self.assertEqual(self.files(), before)

    def test_a_repo_in_a_worktree_that_keeps_its_own_git_folder_stays_as_it_is(self) -> None:
        app = self.submodule_app(self.outside / "app")
        beside = self.submodule_worktree(app, "feat/x", self.outside / "app-feature")
        self.checkout(self.remote(name="own"), beside / "own")
        git("submodule", "add", "-q", self.dir / "own.git", "own", cwd=beside)
        # A gitlink without a .gitmodules entry.
        self.checkout(self.dir / "own.git", beside / "emb")
        git("add", "emb", cwd=beside)
        root, moves, refusals = convert.in_place(app, "epc convert")
        self.fails_moving(convert.Plan(root, None, moves, refusals, "epc convert"))
        before = [snapshot(beside / name) for name in ("own", "emb")]
        self.convert(cwd=app)
        self.assertEqual([snapshot(beside / name) for name in ("own", "emb")], before)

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
        self.convert(cwd=app)
        for name, expected in before.items():
            with self.subTest(name=name):
                tree = trees[name]
                self.assertEqual((state(tree), absolute_links(tree)), expected)
                top = git("rev-parse", "--show-toplevel", cwd=tree / "sub")
                self.assertEqual(Path(top), tree / "sub")
        top = git("rev-parse", "--show-toplevel", cwd=broken / "sub")
        self.assertEqual(Path(top), broken / "sub")
        main = app / "main" / "app"
        git_dir = git("rev-parse", "--absolute-git-dir", cwd=main / "sub")
        self.assertEqual(Path(git_dir), main / ".git" / "modules" / "sub")

    def test_a_move_that_fails_after_relinking_submodules_leaves_every_file_as_it_was(
        self,
    ) -> None:
        app, _, _ = self.submodule_worktrees()
        root, moves, refusals = convert.in_place(app, "epc convert")
        self.fails_moving(convert.Plan(root, None, moves, refusals, "epc convert"))

    def link_relatively(self, worktree: Path) -> None:
        dotgit = worktree / ".git"
        git_dir = dotgit.read_text()[len("gitdir: ") :].strip()
        dotgit.write_text(f"gitdir: {os.path.relpath(git_dir, worktree)}\n")

    def test_a_failed_move_of_a_primary_alone_leaves_every_file_as_it_was(self) -> None:
        folder = self.outside / "project"
        app = self.submodule_app(folder / "app")
        self.link_relatively(self.submodule_worktree(app, "feat/x", folder / "feat/x" / "app"))
        root, moves, refusals = convert.in_place(folder, "epc convert")
        plan = convert.Plan(root, None, moves, refusals, "epc convert")
        self.fails_moving(plan)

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
        root, moves, refusals = convert.in_place(app, "epc convert")
        self.fails_moving(convert.Plan(root, None, moves, refusals, "epc convert"))
        self.convert(cwd=app)
        for name, expected in before.items():
            with self.subTest(name=name):
                self.assertEqual(state(trees[name]), expected)
                if name in written:
                    written_now = self.alternates(trees[name] / "sub").read_bytes()
                    self.assertEqual(written_now, written[name])
        beyond = self.alternates(trees["beyond"] / "sub")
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
        stderr = self.refused(cwd=app)
        self.assertEqual(len(stderr.splitlines()), 1, stderr)
        self.assertIn("cannot move the checkouts", stderr)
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
        stderr = self.refused(cwd=app)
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
        stderr = self.refused(cwd=app)
        removes = [f"git -C {path} worktree remove {path}" for path in linked]
        for remove in removes:
            self.assertIn(f"run `{remove}`", stderr)
        self.assertEqual(snapshot(self.outside), before)
        for remove in removes:
            run(*shlex.split(remove), cwd=self.dir)
        self.convert(cwd=app)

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
            fix,
            out,
        )
        self.assertIn(f"is {relative}", out)
        self.assertNotIn("the remote origin", out)
        self.assertNotIn("the remote mirror", out)
        self.assertEqual(
            self.config(app)["repos"]["app"]["remotes"]["upstream"], str(upstream.resolve())
        )
        run("sh", "-c", fix, cwd=self.dir)
        synced = run(sys.executable, "-B", EPC, "sync", cwd=app, env=self.env).stdout
        self.assertNotIn("the remote upstream", synced)
        git("fetch", "-q", "upstream", cwd=app / "main" / "app")

    def test_epc_convert_lists_a_remote_by_the_path_it_leads_to_once_the_checkouts_moved(
        self,
    ) -> None:
        home = self.dir / "home"
        home.mkdir()
        self.env = dict(self.env, HOME=str(home))
        src = self.outside / "src"
        a = self.checkout(self.remote(name="a"), src / "a")
        b = self.checkout(self.remote(name="b"), src / "b")
        run("git", "clone", "-q", "--bare", a, home / "tilde.git", cwd=self.dir)
        git("remote", "add", "near", "../a", cwd=b)
        git("remote", "add", "full", a, cwd=b)
        git("remote", "add", "scheme", f"file://{a}", cwd=b)
        git("remote", "add", "tilde", "~/tilde.git", cwd=b)
        out = self.convert(src, cwd=self.outside).stdout
        moved = str(src / "main" / "a")
        remotes = self.config(src)["repos"]["b"]["remotes"]
        self.assertEqual(
            (remotes["near"], remotes["full"], remotes["scheme"], remotes["tilde"]),
            (moved, moved, f"file://{moved}", str(home / "tilde.git")),
        )
        fixes = re.findall(r"`(git -C [^`]+ remote set-url [^`]+)`", out)
        self.assertEqual(
            [shlex.split(fix)[-2:] for fix in fixes],
            [["full", moved], ["scheme", f"file://{moved}"]],
            out,
        )
        for fix in fixes:
            run(*shlex.split(fix), cwd=self.dir)
        for name in ("near", "full", "scheme", "tilde"):
            run("git", "fetch", "-q", name, cwd=src / "main" / "b", env=self.env)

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

    def test_a_checkout_that_needs_a_newer_epc_joins_no_workspace(self) -> None:
        ws = self.checkout(self.configured(), self.outside / "ws")
        self.convert(cwd=ws)
        ahead = self.remote({"minimum_version": "v0.11.0", "other": 1}, name="ahead")
        joining = self.checkout(ahead, self.outside / "joining")
        before = snapshot(self.outside)
        said = self.refused(joining, "--dir", ws, cwd=self.outside)
        self.assertRegex(said, r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`")
        self.assertEqual(snapshot(self.outside), before)

    def test_a_workspace_that_holds_a_repo_that_needs_a_newer_epc_takes_no_checkout(
        self,
    ) -> None:
        ws = self.checkout(self.configured(), self.outside / "ws")
        self.convert(cwd=ws)
        (ws / "main" / "app" / "epicycle.json").write_text(
            '{"minimum_version": "v0.11.0", "other": 1}'
        )
        joining = self.checkout(self.remote(name="plain"), self.outside / "joining")
        before = snapshot(self.outside)
        for flags in ((), ("--dry-run",)):
            with self.subTest(flags=flags):
                result = self.run_convert(joining, "--dir", ws, *flags, cwd=self.outside)
                self.assertEqual(result.returncode, 1, result.stdout)
                said = result.stdout + result.stderr
                self.assertRegex(said, r"v0\.11\.0 .*v0\.10\.0.*`pipx install --force epicycle`")
                self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_writes_the_kits_hooks_beside_the_repos_own_and_leaves_those(self) -> None:
        own = "#!/bin/sh\necho own\n"
        for name, remote in (
            ("configured", self.configured("configured")),
            ("plain", self.remote()),
        ):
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

    def follow_steps(self, out: str) -> None:
        """follow, from outside the workspace, for each line on a worktree or a work branch."""
        lines = [t for t in out.splitlines() if "epc feature start " in t]
        epc = (sys.executable, "-B", EPC)
        follow(epc, "\n".join(lines), self.outside, self.env, title="Brought")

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

    def test_epc_convert_leaves_the_linked_worktrees_outside_the_clone_where_they_are_and_working(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.worktree(app, "feat/beside", self.outside / "app-feature")
        detached = self.outside / "app-detached"
        git("worktree", "add", "-q", "--detach", detached, cwd=app)
        (detached / "work.txt").write_text("uncommitted\n")
        locked = self.worktree(app, "feat/locked", self.outside / "app-locked", "--lock")
        out = self.convert(cwd=app).stdout
        self.assertIn(f"the worktree {detached} stays", out)
        main = app / "main" / "app"
        self.assertCountEqual(
            self.listed(main), [(path, False) for path in (main, beside, detached, locked)]
        )
        for tree in (beside, locked):
            self.assertEqual(git("status", "--porcelain", cwd=tree), "")
        self.assertEqual(git("status", "--porcelain", cwd=detached), "?? work.txt")
        self.assertEqual((detached / "work.txt").read_text(), "uncommitted\n")

    def test_epc_convert_leaves_the_worktrees_of_other_repos_as_they_are(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        lib = self.checkout(self.remote(name="lib"), self.outside / "lib")
        copied = self.worktree(app, "feat/x", self.outside / "copied")
        reused = self.worktree(app, "feat/y", self.outside / "reused")
        copy = self.outside / "copy"
        shutil.copytree(app, copy, symlinks=True)
        git("worktree", "remove", reused, cwd=app)
        self.worktree(lib, "feat/y", reused)
        own = self.worktree(copy, "feat/own", self.outside / "own")
        for tree in (copied, reused):
            git("commit", "-q", "--allow-empty", "-m", "feat: later", cwd=tree)
            (tree / "staged.txt").write_text("staged\n")
            git("add", "staged.txt", cwd=tree)
        others = (app, lib, copied, reused)
        before = [snapshot(folder) for folder in others]
        out = self.convert(cwd=copy).stdout
        self.assertEqual([snapshot(folder) for folder in others], before)
        for tree in (copied, reused):
            self.assertNotIn(f"worktree move {tree}", out)
            (line,) = [t for t in out.splitlines() if f"records the worktree {tree}, " in t]
            shutil.rmtree(line.rpartition(" ")[2])
            self.assertEqual(git("status", "--porcelain", cwd=tree), "A  staged.txt")
        self.assertEqual(git("status", "--porcelain", cwd=own), "")
        self.assertEqual(list(work.shared_records(copy / "main" / "app")), [])

    def test_epc_convert_reads_worktrees_recorded_under_the_symlinked_name_of_a_folder(
        self,
    ) -> None:
        real, data = self.outside / "real", self.outside / "data"
        app = self.checkout(self.remote(), real / "app")
        self.worktree(app, "feat/in", app / "trees" / "in")
        self.worktree(app, "feat/beside", real / "beside")
        ws = self.checkout(self.dir / "app.git", real / "ws")
        self.convert(cwd=ws)
        self.worktree(ws / "main" / "app", "feat/x", ws / "feat/x" / "app")
        real.rename(data)
        real.symlink_to(data)
        self.convert(cwd=data / "app")
        for tree in (data / "app" / "main" / "app" / "trees" / "in", data / "beside"):
            self.assertEqual(git("status", "--porcelain", cwd=tree), "")
        self.assertNotIn("worktree move", self.convert("--dry-run", cwd=data / "ws").stdout)

    def test_the_command_printed_for_a_worktree_git_does_not_find_links_it_again(self) -> None:
        old = self.checkout(self.remote(), self.outside / "old")
        unlinked = self.worktree(old, "feat/x", self.outside / "unlinked")
        app = old.rename(self.outside / "app")
        absent = self.worktree(app, "feat/y", self.outside / "absent", "--lock")
        away = absent.rename(self.outside / "away")
        out = self.convert(cwd=app).stdout
        away.rename(absent)
        for tree in (unlinked, absent):
            with self.subTest(tree=tree.name):
                (line,) = [t for t in out.splitlines() if f"the worktree {tree} stays" in t]
                (command,) = commands(line)
                run("sh", "-c", command, cwd=self.outside, env=self.env)
                self.assertEqual(git("status", "--porcelain", cwd=tree), "")

    def test_the_commands_printed_for_a_worktree_make_it_a_feature_worktree(self) -> None:
        for case, repos in (("one repo", ["app"]), ("several repos", ["app", "lib"])):
            with self.subTest(case=case):
                ws = self.outside / f"my {case}"
                trees = []
                for repo in repos:
                    remote = self.remote(name=f"{repo}-{len(repos)}")
                    checkout = self.checkout(remote, ws / repo)
                    beside = self.outside / f"{case} {repo} tree"
                    self.worktree(checkout, "feat/x", beside)
                    (beside / "work.txt").write_text(f"{repo}\n")
                inner = self.worktree(ws / "app", "feat/inner", ws / "app" / "trees" / "inner")
                (inner / "work.txt").write_text("inner\n")
                args = [f"{repo}={ws / repo}" for repo in repos]
                out = self.convert(*args, "--dir", ws, cwd=self.outside).stdout
                lines = [t for t in out.splitlines() if "to bring in " in t]
                self.assertEqual(len(lines), 2, out)
                self.follow_steps(out)
                trees = [(ws / "feat/x" / repo, "feat/x", repo) for repo in repos]
                trees.append((ws / "feat/inner" / "app", "feat/inner", "inner"))
                for tree, branch, held in trees:
                    self.assertEqual(git("branch", "--show-current", cwd=tree), branch)
                    self.assertEqual((tree / "work.txt").read_text(), f"{held}\n")

    def test_the_steps_for_a_worktree_in_the_folder_of_its_branch_bring_it_in_with_its_work(
        self,
    ) -> None:
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "app")
        lib = self.checkout(self.remote(name="lib"), folder / "lib")
        # The first run leaves it: the worktree of lib is in the folder of its branch.
        self.worktree(app, "feat/x", self.outside / "beside")
        around = self.worktree(lib, "feat/x", folder / "feat/x")
        above = self.worktree(app, "fix/deep/y", folder / "fix")
        (around / "lib").mkdir()
        for draft in (around / "lib" / "work.txt", above / "work.txt"):
            draft.write_text("work\n")
        (folder / "feat/x-1").mkdir()
        self.follow_steps(self.convert("app", "lib", cwd=folder).stdout)
        self.follow_steps(self.convert("--dry-run", cwd=folder).stdout)
        for repo, branch in (("app", "feat/x"), ("lib", "feat/x"), ("app", "fix/deep/y")):
            place = folder / branch / repo
            self.assertEqual(git("branch", "--show-current", cwd=place), branch)
            self.assertTrue(git("config", f"branch.{branch}.epicycleStart", cwd=place))
        self.assertEqual((folder / "feat/x" / "lib" / "lib" / "work.txt").read_text(), "work\n")
        self.assertEqual((folder / "fix/deep/y" / "app" / "work.txt").read_text(), "work\n")

    def test_no_printed_step_moves_a_worktree_into_another(self) -> None:
        remote = self.remote()
        for case, places, stays in (
            # places: branch -> folder, "" for a detached worktree.
            # stays: per run of epc convert, folder -> the one in its way.
            (
                "a swap",
                {"feat/x": "feat/y", "feat/y": "feat/x"},
                [{"feat/y": "feat/x", "feat/x": "feat/y"}] * 2,
            ),
            ("a chain", {"feat/x": "beside", "feat/q": "feat/x"}, [{"beside": "feat/x"}, {}]),
            ("a detached one", {"feat/x": "beside", "": "feat/x"}, [{"beside": "feat/x"}] * 2),
        ):
            with self.subTest(case=case):
                folder = self.outside / case
                app = self.checkout(remote, folder / "app")
                for branch, name in places.items():
                    new = ("-b", branch) if branch else ("--detach",)
                    git("worktree", "add", "-q", *new, folder / name, cwd=app)
                    (folder / name / "work.txt").write_text(f"{branch}\n")
                for args, expected in zip(
                    (("app", "--dir", folder), ("--dry-run",)), stays, strict=True
                ):
                    out = self.convert(*args, cwd=folder).stdout
                    for name, other in expected.items():
                        (line,) = [t for t in out.splitlines() if f"{folder / name} stays" in t]
                        self.assertIn(f"the worktree {folder / other} is in the way", line)
                        self.assertNotIn("`", line)
                    if "epc feature start " in out:
                        self.follow_steps(out)
                last = stays[-1]
                for branch, name in places.items():
                    kept = not branch or name in last
                    place = folder / name if kept else folder / branch / "app"
                    self.assertEqual(git("branch", "--show-current", cwd=place), branch)
                    self.assertEqual((place / "work.txt").read_text(), f"{branch}\n")
                listed = git("worktree", "list", "--porcelain", cwd=folder / "main" / "app")
                self.assertNotIn("prunable", listed)

    def test_the_steps_for_a_primary_on_a_work_branch_end_on_the_default_branch(self) -> None:
        remote = self.remote()
        for case in ("a worktree beside", "a worktree inside", "two remotes"):
            with self.subTest(holding_the_default_branch=case):
                app = self.checkout(remote, self.outside / case / "app")
                self.work(app, "feat/x")
                if case == "two remotes":
                    git("remote", "add", "fork", remote, cwd=app)
                    git("fetch", "-q", "fork", cwd=app)
                    git("branch", "-q", "-D", "main", cwd=app)
                else:
                    held = app / "trees" / "m" if case.endswith("inside") else app.parent / "m"
                    git("worktree", "add", "-q", held, "main", cwd=app)
                self.follow_steps(self.convert(cwd=app).stdout)
                main, place = app / "main" / "app", app / "feat/x" / "app"
                self.assertEqual(git("branch", "--show-current", cwd=main), "main")
                self.assertEqual(git("config", "branch.main.remote", cwd=main), "origin")
                self.assertEqual(git("log", "-1", "--format=%s", cwd=place), "feat: feat/x")
                self.assertEqual(git("branch", "--show-current", cwd=place), "feat/x")

    def test_the_plan_names_each_worktree_outside_the_layout_that_stays_where_it_is(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        # git resolves the shorthand to the URL of a host.
        git("remote", "set-url", "origin", "gh:alice/app.git", cwd=app)
        git("config", "url.https://github.com/.insteadOf", "gh:", cwd=app)

        def added(name: str, branch: str, *options: str) -> Path:
            return self.worktree(app, branch, self.outside / name, *options)

        detached = self.outside / "detached"
        git("worktree", "add", "-q", "--detach", detached, cwd=app)
        twin = added("twin", "feat/twin")
        second = self.outside / "twin-2"
        git("worktree", "add", "-q", "-f", second, "feat/twin", cwd=app)
        outer = added("outer", "feat/outer")
        inner = self.worktree(app, "feat/nested", outer / "inner")
        # As after `git submodule deinit`: git still refuses the move.
        emptied = added("emptied", "feat/emptied")
        Path(git("rev-parse", "--absolute-git-dir", cwd=emptied), "modules").mkdir()
        git("switch", "-q", "-c", "feat/work", cwd=app)
        on_default = self.outside / "on-default"
        git("worktree", "add", "-q", on_default, "main", cwd=app)
        cases = {
            detached: "it is detached",
            added("named", "topic"): "topic is not a feature name",
            added("numbered", "12"): "its branch 12 reads as an issue",
            on_default: "the default branch main",
            second: str(twin),
            emptied: "it has submodules",
            outer: f"the worktree {inner} is inside it",
        }
        root, moves, refusals = convert.in_place(app, "epc convert")
        plan = convert.Plan(root, None, moves, refusals, "epc convert")
        self.assertEqual(plan.refusals, [])
        for path, why in cases.items():
            with self.subTest(path=path.name):
                (line,) = [t for t in plan.worktrees if f"the worktree {path} stays" in t]
                self.assertIn(why, line)
        brought = [t for t in plan.worktrees if "to bring in " in t]
        self.assertEqual(len(brought), 2, brought)
        for path, branch in ((twin, "feat/twin"), (inner, "feat/nested")):
            (line,) = [t for t in brought if f"to bring in {path}, run " in t]
            self.assertIn(f"epc feature start {branch} --title <title>`", line)
        (line,) = [t for t in plan.updates if "feat/work" in t]
        self.assertIn("epc feature start feat/work --title <title>`", line)

    def test_the_plan_asks_origin_for_its_default_branch_once(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        git("remote", "set-head", "origin", "-d", cwd=app)
        for name in ("a", "b"):
            self.worktree(app, f"feat/{name}", self.outside / name)
        root, moves, refusals = convert.in_place(app, "epc convert")
        with mock.patch.object(kit_git, "ls_remote", wraps=kit_git.ls_remote) as asked:
            convert.Plan(root, None, moves, refusals, "epc convert")
        self.assertEqual(asked.call_count, 1)

    def test_the_plan_of_a_renamed_workspace_brings_in_a_folder_holding_another_branch(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        self.worktree(ws / "main" / "app", "feat/x", ws / "feat/x" / "app")
        git("switch", "-q", "-c", "feat/z", cwd=ws / "feat/x" / "app")
        renamed = ws.rename(self.outside / "renamed")
        out = self.convert("--dry-run", cwd=renamed).stdout
        self.assertIn(f"to bring in {renamed / 'feat/x' / 'app'}, run ", out)
        (first,) = [t for t in out.splitlines() if "epc sync`" in t]
        self.assertLess(out.index(first), out.index("to bring in "))
        run(sys.executable, "-B", EPC, "sync", cwd=renamed, env=self.env)
        self.follow_steps(out)
        place = renamed / "feat/z" / "app"
        self.assertEqual(git("branch", "--show-current", cwd=place), "feat/z")
        # With no worktree in the wrong place, git's records are stale all the same.
        moved = renamed.rename(self.outside / "moved")
        self.assertIn("epc sync`", self.convert(cwd=moved).stdout)

    def test_the_plan_says_that_a_worktree_whose_place_is_not_free_stays(self) -> None:
        folder = self.outside / "project"
        app = self.checkout(self.remote(), folder / "app")
        taken = self.worktree(app, "feat/taken", self.outside / "taken")
        (folder / "feat/taken" / "app").mkdir(parents=True)
        (folder / "feat/taken" / "app" / "held").write_text("held\n")
        plan = convert.Plan(
            *convert.joined([spec("app", url=False)], ".", folder, "epc convert"), "epc convert"
        )
        (line,) = plan.worktrees
        self.assertIn(f"the worktree {taken} stays", line)
        self.assertIn(f"{folder / 'feat/taken' / 'app'} is taken", line)

    def test_epc_convert_keeps_each_worktree_working_where_the_repo_links_worktrees_by_relative_paths(
        self,
    ) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        relative = ("-c", "worktree.useRelativePaths=true", "worktree", "add", "-q", "-b")
        git(*relative, "feat/beside", self.outside / "app-feature", cwd=app)
        if Path(
            (self.outside / "app-feature" / ".git").read_text()[len("gitdir: ") :].strip()
        ).is_absolute():
            self.skipTest("this git writes an absolute path in a worktree's .git file")
        git(*relative, "feat/inner", app / "trees" / "inner", cwd=app)
        self.convert(cwd=app)
        main = app / "main" / "app"
        moved = [self.outside / "app-feature", main / "trees" / "inner"]
        self.assertCountEqual(self.listed(main), [(main, False), *((p, False) for p in moved)])
        for worktree in moved:
            with self.subTest(worktree=worktree.name):
                self.assertEqual(git("status", "--porcelain", cwd=worktree), "")
                self.assertEqual(
                    Path(
                        git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=worktree)
                    ),
                    main / ".git",
                )

    def test_a_convert_that_cannot_repair_a_worktrees_link_moves_nothing(self) -> None:
        app = self.checkout(self.remote(), self.outside / "app")
        beside = self.worktree(app, "feat/beside", self.outside / "app-feature")
        before = self.files()
        writable = self.unwritable(beside / ".git")
        sealed = self.unwritable(beside)
        stderr = self.refused(cwd=app)
        self.assertIn("cannot move the checkouts", stderr)
        self.assertIn(str(beside), stderr)
        sealed()
        writable()
        self.assertEqual(self.files(), before)

    def test_epc_convert_in_a_workspace_prints_that_it_is_already_the_workspace_and_changes_nothing(
        self,
    ) -> None:
        app = self.checkout(self.configured(), self.outside / "app")
        self.convert(cwd=app)
        tree = app / "feat/x" / "app"
        git("worktree", "add", "-q", "-b", "feat/y", tree, cwd=app / "main" / "app")
        shutil.rmtree(app / ".claude")
        before = snapshot(self.outside)
        out = self.convert(".", cwd=app / "main" / "app").stdout
        self.assertIn(f"epc: {app} is already the workspace", out)
        self.assertIn(f"cd {app} && epc sync`", out)
        self.assertNotIn("dry run", out)
        (line,) = [t for t in out.splitlines() if str(tree) in t]
        self.assertIn(f"to bring in {tree}, run ", line)
        self.assertNotIn("after converting", line)
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_convert_of_a_folder_inside_a_workspace_that_is_no_checkout_of_it_refuses_naming_it(
        self,
    ) -> None:
        ws = self.checkout(self.remote(), self.outside / "ws")
        self.convert(cwd=ws)
        other = self.checkout(self.remote(name="other"), ws / "stuff" / "other")
        before = snapshot(self.outside)
        for cwd in (other, other.parent):
            with self.subTest(cwd=cwd.name):
                refused = self.refused(cwd=cwd)
                for value in (f"{other} ", f"`epc convert <its new path> --dir {ws}`"):
                    self.assertIn(value, refused)
                self.assertEqual(snapshot(self.outside), before)

    def test_a_second_convert_changes_no_file(self) -> None:
        app = self.checkout(self.configured(), self.outside / "app")
        git("worktree", "add", "-q", "-b", "feat/beside", self.outside / "app-feature", cwd=app)
        self.convert(cwd=app)
        before = snapshot(self.outside)
        for cwd in (app, app / "main" / "app" / "src"):
            with self.subTest(cwd=str(cwd.relative_to(app))):
                self.convert(cwd=cwd)
                self.assertEqual(snapshot(self.outside), before)
