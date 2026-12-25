"""lib/epicycle/layout.py and the workspace config: checkout paths, places and kinds, commands."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "workspace" / "epicycle.json").read_text())

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402
from epicycle import git as kit_git  # noqa: E402
from epicycle import install  # noqa: E402
from epicycle import launcher  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import sync  # noqa: E402

# The cache folder ENV names, empty at first: git and epc take their turns there.
CACHE = tempfile.mkdtemp(prefix="epicycle-cache.")
atexit.register(shutil.rmtree, CACHE, True)
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))}
ENV.update(
    GIT_CONFIG_GLOBAL=str(GITCONFIG),
    GIT_CONFIG_NOSYSTEM="1",
    XDG_CONFIG_HOME=os.devnull,
    GIT_AUTHOR_NAME="test",
    GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test",
    GIT_COMMITTER_EMAIL="test@example.invalid",
    XDG_CACHE_HOME=CACHE,
)


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True)


def workspace_config(repos: list[str]) -> dict[str, Any]:
    return dict(FIXTURE, repos={name: FIXTURE["repos"][name] for name in repos})


def write_workspace(root: Path, data: Mapping[str, object]) -> layout.Workspace:
    root.mkdir(parents=True, exist_ok=True)
    (root / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
    return config.load_workspace(root)


def build(root: Path, repos: list[str]) -> layout.Workspace:
    ws = write_workspace(root, workspace_config(repos))
    for repo in repos:
        primary = layout.path(ws, repo)
        primary.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=primary)
        if repo == "app":
            (primary / "epicycle.json").write_text(json.dumps({"check": "make app-check"}))
        (primary / "src").mkdir()
        (primary / "src" / "readme").write_text(f"{repo}\n")
        git("add", "-A", cwd=primary)
        git("commit", "-q", "-m", "chore: start", cwd=primary)
        feature, task = (
            layout.path(ws, repo, "feat/data"),
            layout.path(ws, repo, "feat/data", "1.1"),
        )
        if repo == "lib":
            for peer in (feature, task):
                git(
                    "worktree",
                    "add",
                    "-q",
                    "--detach",
                    "--lock",
                    "--reason",
                    layout.PEER_LOCK,
                    str(peer),
                    "main",
                    cwd=primary,
                )
        else:
            git("worktree", "add", "-q", "-b", "feat/data", str(feature), cwd=primary)
            git(
                "worktree",
                "add",
                "-q",
                "-b",
                "task/feat/data/1.1",
                str(task),
                "feat/data",
                cwd=primary,
            )
    return ws


def off_layout_worktrees(folder: Path) -> dict[str, tuple[Path, Path]]:
    """Returns {shape: (workspace root, linked worktree of app off the layout's places)}."""
    out = {}
    for shape, repos, rel, branch in (
        ("inside the primary", ["app"], "main/app/.wt/in", "feat/in"),
        ("off-layout, one repo", ["app"], "odd/place", "feat/odd"),
        ("under a dot folder", ["app"], ".wts/dot", "fix/dot"),
        ("off-layout, two repos", ["app", "lib"], "fix-b", "fix/b"),
        ("below main/", ["app"], "main/app/wt/app", "feat/wt"),
        ("below main/ in another case", ["app"], "Main/x/app", "feat/up"),
    ):
        ws = build(folder / shape.replace(" ", "-").replace(",", ""), repos)
        worktree = ws.root / rel
        git("worktree", "add", "-q", "-b", branch, str(worktree), cwd=layout.path(ws, "app"))
        out[shape] = (ws.root, worktree)
    return out


def located(directory: Path) -> layout.Place:
    found = layout.locate(directory)
    assert found is not None
    return found


def place(
    directory: Path,
) -> tuple[Path, str | None, str | None, str | None, str | None, Path | None]:
    found = located(directory)
    return (found.workspace.root, found.repo, found.kind, found.folder, found.task, found.root)


class LayoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="epicycle-layout.")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ws = self.tmp / "ws"

    def test_the_layout_puts_a_one_repo_workspace_s_checkouts_under_the_repo_s_name(self) -> None:
        ws = write_workspace(self.ws, workspace_config(["app"]))
        self.assertEqual(layout.path(ws, "app"), self.ws / "main" / "app")
        self.assertEqual(layout.path(ws, "app", "feat/data"), self.ws / "feat" / "data" / "app")
        self.assertEqual(
            layout.path(ws, "app", "feat/data/tables"), self.ws / "feat" / "data" / "tables" / "app"
        )
        self.assertEqual(
            layout.path(ws, "app", "feat/data", "1.1"),
            self.ws / ".tasks" / "feat" / "data" / "1.1" / "app",
        )
        self.assertEqual(layout.path(ws, "app", "release"), self.ws / "release" / "app")

    def test_the_layout_puts_a_several_repo_workspace_s_checkouts_under_each_repo_s_name(
        self,
    ) -> None:
        ws = write_workspace(self.ws, workspace_config(["app", "lib"]))
        self.assertEqual(layout.path(ws, "lib"), self.ws / "main" / "lib")
        self.assertEqual(layout.path(ws, "lib", "feat/data"), self.ws / "feat" / "data" / "lib")
        self.assertEqual(
            layout.path(ws, "app", "feat/data", "1.1"),
            self.ws / ".tasks" / "feat" / "data" / "1.1" / "app",
        )
        with self.assertRaisesRegex(layout.LayoutError, "no repo 'web'"):
            layout.path(ws, "web", "feat/data")

    def test_the_layout_names_the_workspace_repo_kind_and_branch_folder_of_a_directory_in_each_kind_of_checkout(
        self,
    ) -> None:
        one = self.tmp / "one"
        build(one, ["app"])
        self.assertEqual(
            place(one / "main" / "app" / "src"),
            (one, "app", "primary", "main", None, one / "main" / "app"),
        )
        self.assertEqual(
            place(one / "feat" / "data" / "app" / "src"),
            (one, "app", "feature", "feat/data", None, one / "feat" / "data" / "app"),
        )
        task = one / ".tasks" / "feat" / "data" / "1.1" / "app"
        self.assertEqual(place(task / "src"), (one, "app", "task", "feat/data", "1.1", task))

        build(self.ws, ["app", "lib"])
        for directory, expected in [
            (
                self.ws / "main" / "lib" / "src",
                ("lib", "primary", "main", None, self.ws / "main" / "lib"),
            ),
            (
                self.ws / "feat" / "data" / "app",
                ("app", "feature", "feat/data", None, self.ws / "feat" / "data" / "app"),
            ),
            (
                self.ws / "feat" / "data" / "lib" / "src",
                ("lib", "peer", "feat/data", None, self.ws / "feat" / "data" / "lib"),
            ),
        ]:
            self.assertEqual(place(directory), (self.ws, *expected), directory)

        for directory in (
            self.ws,
            self.ws / ".notes",
            self.ws / ".tasks",
            self.ws / "feat",
            self.ws / "feat" / "data",
            self.ws / ".tasks" / "feat" / "data" / "1.1",
        ):
            directory.mkdir(exist_ok=True)
            self.assertEqual(place(directory), (self.ws, None, None, None, None, None), directory)
        self.assertIsNone(layout.locate(self.tmp))

    def test_the_layout_tells_a_peer_in_a_task_folder_from_the_task_s_own_worktree_by_its_lock(
        self,
    ) -> None:
        build(self.ws, ["app", "lib"])
        folder = self.ws / ".tasks" / "feat" / "data" / "1.1"
        self.assertEqual(
            place(folder / "app" / "src"),
            (self.ws, "app", "task", "feat/data", "1.1", folder / "app"),
        )
        self.assertEqual(
            place(folder / "lib" / "src"),
            (self.ws, "lib", "peer", "feat/data", "1.1", folder / "lib"),
        )
        git("worktree", "unlock", str(folder / "lib"), cwd=self.ws / "main" / "lib")
        self.assertEqual(located(folder / "lib").kind, "task")

    def test_the_layout_names_a_worktree_locked_for_another_reason_by_its_place(self) -> None:
        build(self.ws, ["app", "lib"])
        primary = self.ws / "main" / "app"
        git(
            "worktree",
            "lock",
            "--reason",
            "on a removable drive",
            str(self.ws / "feat" / "data" / "app"),
            cwd=primary,
        )
        git(
            "worktree",
            "lock",
            str(self.ws / ".tasks" / "feat" / "data" / "1.1" / "app"),
            cwd=primary,
        )
        self.assertEqual(located(self.ws / "feat" / "data" / "app").kind, "feature")
        self.assertEqual(located(self.ws / ".tasks" / "feat" / "data" / "1.1" / "app").kind, "task")

    def test_the_layout_names_a_feature_worktree_with_a_detached_head_a_feature(self) -> None:
        build(self.ws, ["app", "lib"])
        git("checkout", "-q", "--detach", cwd=self.ws / "feat" / "data" / "app")
        self.assertEqual(located(self.ws / "feat" / "data" / "app" / "src").kind, "feature")

    def test_the_layout_follows_a_relative_gitdir_path_in_a_worktree_s_git_file(self) -> None:
        build(self.ws, ["app", "lib"])
        peer = self.ws / ".tasks" / "feat" / "data" / "1.1" / "lib"
        gitdir = Path((peer / ".git").read_text().split(":", 1)[1].strip())
        (peer / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, peer)}\n")
        git("rev-parse", "--git-dir", cwd=peer)
        self.assertEqual(located(peer / "src").kind, "peer")

    def test_the_layout_names_a_checkout_s_kind_while_git_is_absent_from_path(self) -> None:
        build(self.ws, ["app", "lib"])
        folder = self.ws / ".tasks" / "feat" / "data" / "1.1"
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); from epicycle import layout; "
            "print(' '.join(layout.locate(d).kind for d in sys.argv[2:]))"
        )
        empty = self.tmp / "empty-path"
        empty.mkdir()
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                probe,
                str(ROOT / "lib"),
                str(self.ws / "main" / "app"),
                str(self.ws / "feat" / "data" / "app"),
                str(folder / "app"),
                str(folder / "lib"),
            ],
            env=dict(ENV, PATH=str(empty)),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.split(), ["primary", "feature", "task", "peer"])

    def test_the_layout_names_a_linked_worktree_off_its_places_a_feature_worktree_of_its_repo_rooted_at_its_own_folder(
        self,
    ) -> None:
        for shape, (ws, worktree) in off_layout_worktrees(self.tmp).items():
            with self.subTest(shape):
                (worktree / "src" / "deep").mkdir()
                self.assertEqual(
                    place(worktree / "src" / "deep"), (ws, "app", "feature", None, None, worktree)
                )
                primary = ws / "main" / "app"
                self.assertEqual(located(primary / "src").root, primary.resolve())
                self.assertEqual(located(primary / "src").kind, "primary")

    def test_the_layout_gives_no_kind_to_a_clone_a_submodule_or_a_separate_git_dir_checkout_in_a_workspace(
        self,
    ) -> None:
        build(self.ws, ["app"])
        primary = self.ws / "main" / "app"
        clone, separate = self.ws / "tmp" / "foo", self.ws / "tmp" / "sep"
        git("clone", "-q", str(primary), str(clone), cwd=self.tmp)
        git(
            "clone",
            "-q",
            "--separate-git-dir",
            str(self.tmp / "sep.git"),
            str(primary),
            str(separate),
            cwd=self.tmp,
        )
        git(
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(primary),
            "sub",
            cwd=primary,
        )
        for checkout in (clone, separate, primary / "sub"):
            with self.subTest(checkout=checkout.name):
                self.assertEqual(
                    place(checkout / "src"), (self.ws, None, None, None, None, checkout)
                )
        (self.ws / ".scratch").mkdir()
        git("clone", "-q", str(primary), str(self.ws / ".scratch" / "foo"), cwd=self.tmp)
        self.assertIsNone(located(self.ws / ".scratch" / "foo").root)

    def test_the_layout_lists_each_linked_worktree_of_a_primary_checkout_wherever_it_sits(
        self,
    ) -> None:
        for shape, (ws, worktree) in off_layout_worktrees(self.tmp).items():
            with self.subTest(shape):
                primary = ws / "main" / "app"
                self.assertIn(worktree, layout.linked_worktrees(primary))

    def test_the_layout_names_any_other_linked_worktree_under_tasks_a_task(self) -> None:
        build(self.ws, ["app"])
        worktree = self.ws / ".tasks" / "loose"
        git(
            "worktree", "add", "-q", "-b", "feat/loose", str(worktree), cwd=self.ws / "main" / "app"
        )
        self.assertEqual(place(worktree / "src"), (self.ws, "app", "task", None, None, worktree))

    def test_the_layout_names_the_workspace_of_a_linked_worktree_outside_it(self) -> None:
        build(self.ws, ["app", "lib"])
        outside = self.tmp / "beside"
        git("worktree", "add", "-q", "-b", "fix/b", str(outside), cwd=self.ws / "main" / "app")
        self.assertEqual(layout.stray_workspace(outside), self.ws)
        git("checkout", "-q", "--detach", cwd=outside)
        self.assertEqual(layout.stray_workspace(outside), self.ws)
        for inside in (self.ws / "feat" / "data" / "app", self.ws / "main" / "app"):
            self.assertIsNone(layout.stray_workspace(inside), inside)

    def test_the_layout_lists_every_checkout_of_a_workspace_with_its_place(self) -> None:
        build(self.ws, ["app", "lib"])
        (self.ws / ".notes" / "scratch").mkdir(parents=True)
        task = self.ws / ".tasks" / "feat" / "data" / "1.1"
        listed = [
            (p.repo, p.kind, p.folder, p.task, p.root)
            for p in layout.checkouts(config.load_workspace(self.ws))
        ]
        self.assertEqual(
            sorted(listed, key=lambda p: str(p[4])),
            sorted(
                [
                    ("app", "task", "feat/data", "1.1", task / "app"),
                    ("lib", "peer", "feat/data", "1.1", task / "lib"),
                    ("app", "feature", "feat/data", None, self.ws / "feat" / "data" / "app"),
                    ("lib", "peer", "feat/data", None, self.ws / "feat" / "data" / "lib"),
                    ("app", "primary", "main", None, self.ws / "main" / "app"),
                    ("lib", "primary", "main", None, self.ws / "main" / "lib"),
                ],
                key=lambda p: str(p[4]),
            ),
        )

    def roots(self) -> list[Path | None]:
        return [found.root for found in layout.checkouts(config.load_workspace(self.ws))]

    def test_the_layout_lists_no_checkout_for_a_root_folder_no_worktree_record_names(self) -> None:
        build(self.ws, ["app"])
        primary, clone = self.ws / "main" / "app", self.ws / "feat" / "z" / "app"
        listed = self.roots()
        git("clone", "-q", str(primary), str(clone), cwd=self.tmp)
        self.assertEqual(self.roots(), listed)

    def test_the_layout_leaves_out_a_worktree_record_whose_folder_is_gone(self) -> None:
        build(self.ws, ["app"])
        feature = self.ws / "feat" / "data" / "app"
        shutil.rmtree(feature)
        self.assertEqual(
            self.roots(),
            [self.ws / "main" / "app", self.ws / ".tasks" / "feat" / "data" / "1.1" / "app"],
        )

    def test_the_layout_finds_a_linked_worktree_at_its_place_after_the_workspace_moved(
        self,
    ) -> None:
        build(self.ws, ["app"])
        moved = self.ws.rename(self.tmp / "moved")
        recorded = layout.linked_worktrees(moved / "main" / "app")
        self.assertIn(self.ws / "feat" / "data" / "app", recorded)
        self.ws = moved
        self.assertIn(moved / "feat" / "data" / "app", self.roots())

    def test_a_fixture_workspace_inside_a_checkout_is_no_workspace(self) -> None:
        repo = self.tmp / "repo"
        (repo / "fixtures").mkdir(parents=True)
        git("init", "-q", cwd=repo)
        for folder in (repo, repo / "fixtures"):
            (folder / "epicycle.json").write_text(json.dumps(FIXTURE))
            self.assertIsNone(layout.locate(folder), folder)
        # A listed primary whose .git is a file makes no workspace of a folder in a checkout.
        (repo / "fixtures" / "main" / "app").mkdir(parents=True)
        (repo / "fixtures" / "main" / "app" / ".git").write_text("gitdir: elsewhere\n")
        self.assertIsNone(layout.locate(repo / "fixtures"))
        # Nor does a symlink, or a repo name, leading to a checkout elsewhere.
        (repo / "linked" / "main").mkdir(parents=True)
        (repo / "linked" / "main" / "app").symlink_to("../..")
        for name in ("app", "../..", str(repo)):
            (repo / "linked" / "epicycle.json").write_text(
                json.dumps({"version": "main", "repos": {name: {}}})
            )
            self.assertIsNone(layout.locate(repo / "linked"), name)
        kit_fixture = ROOT / "tests" / "fixtures" / "workspace"
        self.assertNotEqual(layout.find_workspace(kit_fixture), kit_fixture)

    def test_an_empty_workspace_outside_any_checkout_is_found_and_one_inside_a_checkout_is_not(
        self,
    ) -> None:
        outside = write_workspace(self.tmp / "outside", {"repos": {}}).root
        self.assertIsNone(layout.checkout_root(outside))
        self.assertEqual(layout.find_workspace(outside), outside)
        repo = self.tmp / "repo"
        git("init", "-q", str(repo), cwd=self.tmp)
        inside = write_workspace(repo / "ws", {"repos": {}}).root
        self.assertIsNone(layout.find_workspace(inside))

    def test_a_workspace_inside_an_unrelated_git_repo_is_found(self) -> None:
        home = self.tmp / "home"
        home.mkdir()
        git("init", "-q", cwd=home)
        ws = home / "code" / "ws"
        build(ws, ["app", "lib"])
        found = located(ws / "feat" / "data" / "app" / "src")
        self.assertEqual((found.workspace.root, found.repo, found.kind), (ws, "app", "feature"))
        one = home / "one"
        build(one, ["app"])
        self.assertEqual(located(one / "main" / "app").kind, "primary")

    def test_the_layout_finds_a_workspace_whose_repos_are_empty_or_whose_primary_checkouts_are_absent(
        self,
    ) -> None:
        empty = self.tmp / "empty"
        write_workspace(empty, {"repos": {}})
        (empty / "notes").mkdir()
        self.assertEqual(layout.find_workspace(empty / "notes"), empty)
        self.assertEqual(list(layout.checkouts(config.load_workspace(empty))), [])
        absent = self.tmp / "absent"
        ws = write_workspace(absent, workspace_config(["app", "lib"]))
        layout.path(ws, "app").mkdir(parents=True)
        found = located(layout.path(ws, "app"))
        self.assertEqual((found.workspace.root, found.root, found.kind), (absent, None, None))
        self.assertEqual(sorted(found.workspace.repos), ["app", "lib"])

    def test_a_workspace_candidate_whose_epicycle_json_fails_to_parse_is_refused_naming_the_file(
        self,
    ) -> None:
        self.ws.mkdir()
        (self.ws / "epicycle.json").write_text('{"repos": {},}')
        with self.assertRaisesRegex(
            layout.LayoutError, f"{self.ws / 'epicycle.json'} is not valid JSON"
        ):
            layout.locate(self.ws)

    def test_a_workspace_candidate_whose_repos_is_no_object_is_refused_naming_the_file(
        self,
    ) -> None:
        build(self.ws, ["app"])
        for repos in (1, ["app"]):
            (self.ws / "epicycle.json").write_text(json.dumps({"repos": repos}))
            with (
                self.subTest(repos=repos),
                self.assertRaisesRegex(
                    layout.LayoutError, f"{self.ws / 'epicycle.json'}: repos must be an object"
                ),
            ):
                layout.locate(self.ws / "main" / "app")

    def test_the_layout_refuses_a_branch_folder_named_main_which_the_primary_takes(self) -> None:
        ws = write_workspace(self.ws, workspace_config(["app"]))
        with self.assertRaisesRegex(layout.LayoutError, "'main'"):
            layout.path(ws, "app", "main")

    def test_the_layout_refuses_a_branch_whose_folder_would_leave_the_root_s_folders(self) -> None:
        ws = write_workspace(self.ws, workspace_config(["app"]))
        for branch in ("..", ".", "feat/..", "/feat"):
            with self.subTest(branch=branch), self.assertRaises(layout.LayoutError):
                layout.task_home(ws, branch)

    def test_the_layout_reads_a_branch_in_its_case_beside_a_user_s_folder_in_another(self) -> None:
        build(self.ws, ["app"])
        (self.ws / "Docs").mkdir()
        (self.ws / "Docs" / "notes").write_text("mine\n")
        ws = config.load_workspace(self.ws)
        worktree = layout.path(ws, "app", "docs/x")
        git("worktree", "add", "-q", "-b", "docs/x", str(worktree), cwd=layout.path(ws, "app"))
        # A disk folding case holds docs/x in Docs, and a command run there gets that path.
        typed = self.ws / "Docs" / "x" / "app"
        if not typed.exists():
            self.skipTest("a case-sensitive filesystem")
        found = located(typed / "src")
        self.assertEqual((found.folder, found.kind, found.root), ("docs/x", "feature", worktree))

    def test_a_checkout_holding_epicycle_json_takes_its_own_commands_one_without_takes_the_workspace_s_entry_for_its_repo(
        self,
    ) -> None:
        ws = write_workspace(self.ws, FIXTURE)
        for repo in ("app", "lib", "docs"):
            layout.path(ws, repo).mkdir(parents=True)
        (layout.path(ws, "app") / "epicycle.json").write_text(
            json.dumps({"check": "make app-check"})
        )
        ws.repos["app"]["check"] = "make workspace-check"
        own = config.checkout_commands(ws, "app", layout.path(ws, "app"))
        self.assertEqual(own.check_feature, "make app-check")
        entry = config.checkout_commands(ws, "lib", layout.path(ws, "lib"))
        self.assertEqual(
            (entry.check_feature, entry.check_pr), ("make lib-check", "make lib-check")
        )
        self.assertFalse(config.checkout_commands(ws, "docs", layout.path(ws, "docs")).holds_check)

    def test_a_workspace_config_with_an_unknown_field_or_an_unknown_check_or_checkout_key_is_refused_naming_it(
        self,
    ) -> None:
        cases = [
            (
                dict(FIXTURE, peers=["lib"]),
                "unknown field 'peers'; the workspace's epicycle.json holds repos, version, commit",
            ),
            (
                dict(FIXTURE, repos={"lib": {"remotes": {"origin": "u"}, "upstream": "v"}}),
                "unknown field 'repos.lib.upstream'",
            ),
            (
                dict(
                    FIXTURE,
                    repos={
                        "lib": {
                            "remotes": {"origin": "u"},
                            "check": {"feature": "true", "lint": "x"},
                        }
                    },
                ),
                "unknown field 'repos.lib.check.lint'; a workspace entry's check holds feature, pr",
            ),
            (
                dict(
                    FIXTURE, repos={"lib": {"remotes": {"origin": "u"}, "checkout": {"clean": "x"}}}
                ),
                "unknown field 'repos.lib.checkout.clean'; checkout holds setup, teardown, prune",
            ),
            (
                dict(
                    FIXTURE, repos={"lib": {"remotes": {"origin": "u"}, "check": {"feature": ""}}}
                ),
                "repos.lib.check.feature must be a non-empty string",
            ),
            (
                dict(
                    FIXTURE, repos={"lib": {"remotes": {"origin": "u"}, "check": {"commit": "x"}}}
                ),
                "unknown field 'repos.lib.check.commit'; a workspace entry's check holds feature, pr",
            ),
            (
                dict(FIXTURE, repos={"lib": {"remotes": {"origin": "u"}, "check": {}}}),
                "repos.lib.check holds no command; name feature or pr",
            ),
            (
                dict(FIXTURE, repos={"lib": {"remotes": {"origin": "u", "upstream": ""}}}),
                "repos.lib.remotes.upstream must be a non-empty string",
            ),
        ]
        for data, named in cases:
            with self.subTest(named=named), self.assertRaises(config.ConfigError) as raised:
                write_workspace(self.ws, data)
            self.assertIn(named, str(raised.exception))

    def test_a_workspace_pin_breaking_its_shape_is_refused_naming_it(self) -> None:
        cases = [
            (dict(FIXTURE, version=""), "version must be a non-empty string"),
            (dict(FIXTURE, commit=1), "commit must be a non-empty string"),
            ({"repos": FIXTURE["repos"], "commit": "c"}, "commit takes the version it belongs to"),
            (
                dict(FIXTURE, version="main", commit="c"),
                "version main runs the kit's primary checkout and takes no commit",
            ),
        ]
        for data, named in cases:
            with self.subTest(named=named), self.assertRaises(config.ConfigError) as raised:
                write_workspace(self.ws, data)
            self.assertIn(named, str(raised.exception))
        self.assertEqual(write_workspace(self.ws, dict(FIXTURE, version="main")).version, "main")

    def test_a_repo_name_holding_a_character_outside_letters_digits_dot_underscore_and_hyphen_is_refused(
        self,
    ) -> None:
        for name in (".git", ".hidden", "-app", "a/b", "a\\b", "", "a b", "app:x", "caf\u00e9"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(
                    config.ConfigError,
                    "names no repo folder: letters, digits, ., _ and -, opening with neither",
                ),
            ):
                write_workspace(self.ws, dict(FIXTURE, repos={name: {"remotes": {"origin": "u"}}}))
        ws = write_workspace(
            self.ws, dict(FIXTURE, repos={"_a.b-C9": {"remotes": {"origin": "u"}}})
        )
        self.assertEqual(list(ws.repos), ["_a.b-C9"])

    def test_two_repo_names_equal_ignoring_case_are_refused(self) -> None:
        repos = {"App": {"remotes": {"origin": "u"}}, "app": {"remotes": {"origin": "v"}}}
        with self.assertRaisesRegex(
            config.ConfigError, "repos holds App and app, one name ignoring case"
        ):
            write_workspace(self.ws, dict(FIXTURE, repos=repos))

    def test_a_workspace_config_repeating_a_repo_name_is_refused(self) -> None:
        self.ws.mkdir()
        (self.ws / "epicycle.json").write_text(
            '{"repos": {"app": {"remotes": {"origin": "u"}}, "app": {"remotes": {"origin": "v"}}}}'
        )
        with self.assertRaisesRegex(config.ConfigError, "repos holds app more than once"):
            config.load_workspace(self.ws)

    def test_two_repos_with_one_origin_are_refused(self) -> None:
        repos = {
            "app": {"remotes": {"origin": "u"}},
            "app2": {"remotes": {"origin": "u", "upstream": "v"}},
        }
        with self.assertRaisesRegex(config.ConfigError, "repos app and app2 share the origin u"):
            write_workspace(self.ws, dict(FIXTURE, repos=repos))

    def test_bare_url_drops_the_user_part_of_an_http_url_alone(self) -> None:
        for url, bare in (
            ("https://alice:s3cret@example.com/o/r.git", "https://example.com/o/r.git"),
            ("https://s3cret@example.com/o/r.git", "https://example.com/o/r.git"),
            ("HTTP://alice:s3@cret@example.com:8080", "HTTP://example.com:8080"),
            ("https://example.com/o/r@v1", "https://example.com/o/r@v1"),
            ("https://example.com?q=a@b", "https://example.com?q=a@b"),
            ("https://example.com#a@b", "https://example.com#a@b"),
            ("ftp://alice:s3cret@example.com/r.git", "ftp://example.com/r.git"),
            ("ftps://s3cret@example.com/r.git", "ftps://example.com/r.git"),
            ("http::https://s3cret@example.com/r.git", "http::https://example.com/r.git"),
            ("ssh://git@example.com/o/r.git", "ssh://git@example.com/o/r.git"),
            ("git@example.com:o/r.git", "git@example.com:o/r.git"),
            ("/srv/a@b/r.git", "/srv/a@b/r.git"),
        ):
            with self.subTest(url=url):
                self.assertEqual(layout.bare_url(url), bare)

    def test_bare_text_drops_the_user_part_of_each_http_url(self) -> None:
        self.assertEqual(
            layout.bare_text("no 'https://a:b'c@example.com/r', see http://d@example.com by e@f"),
            "no 'https://example.com/r', see http://example.com by e@f",
        )

    def test_a_remote_url_holding_a_user_part_is_refused_without_printing_it(self) -> None:
        url = "https://alice:s3cret@example.com/o/r.git"
        repos = {
            "app": {"remotes": {"origin": url}},
            "app2": {"remotes": {"origin": url, "upstream": "https://s3cret@example.com/x"}},
        }
        with self.assertRaises(config.ConfigError) as raised:
            write_workspace(self.ws, dict(FIXTURE, repos=repos))
        said = str(raised.exception)
        for remote in ("app.remotes.origin", "app2.remotes.origin", "app2.remotes.upstream"):
            self.assertIn(f"repos.{remote} holds credentials", said)
        self.assertNotIn("alice", said)
        self.assertNotIn("s3cret", said)

    def test_the_commands_of_a_repo_the_workspace_lacks_are_refused_naming_it(self) -> None:
        ws = write_workspace(self.ws, FIXTURE)
        with self.assertRaisesRegex(config.ConfigError, "no repo 'web'"):
            config.checkout_commands(ws, "web", self.ws / "main" / "web")

    def test_a_repos_entry_without_remotes_origin_is_refused_naming_the_repo(self) -> None:
        for entry in (
            {"check": "true"},
            {"remotes": {"upstream": "u"}},
            {"remotes": "u"},
            {"origin": "u"},
        ):
            with (
                self.subTest(entry=entry),
                self.assertRaisesRegex(
                    config.ConfigError, r"repos\.lib\.remotes\.origin is required"
                ),
            ):
                write_workspace(
                    self.ws, dict(FIXTURE, repos={"app": FIXTURE["repos"]["app"], "lib": entry})
                )

    def test_a_repo_is_managed_where_its_entry_says_true_and_by_no_file_of_its_own(self) -> None:
        remotes = {"remotes": {"origin": "u"}}
        bare, holding = self.tmp / "bare", self.tmp / "holding"
        for folder in (bare, holding):
            folder.mkdir()
        (holding / "epicycle.json").write_text('{"check": "own"}')
        for entry, managed, named in (
            (remotes, False, True),
            ({**remotes, "managed": False}, False, False),
            ({**remotes, "managed": True}, True, False),
        ):
            with self.subTest(entry=entry):
                ws = write_workspace(self.ws, {"repos": {"app": entry}})
                self.assertEqual(config.managed(ws, "app"), managed)
                self.assertIsNone(config.unread(ws, "app", bare))
                line = config.unread(ws, "app", holding) or ""
                for command in ("`epc repo manage app`", "`epc repo unmanage app`"):
                    self.assertEqual(command in line, named)
        self.assertFalse(config.managed(ws, "web"))
        with self.assertRaisesRegex(config.ConfigError, r"repos\.app\.managed must be true or"):
            write_workspace(self.ws, {"repos": {"app": {**remotes, "managed": "yes"}}})


class WriteWholeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-layout.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = self.dir / "file"

    def mode(self) -> int:
        return self.path.stat().st_mode & 0o777

    def test_a_write_that_fails_leaves_the_former_file_whole_and_no_other_beside_it(self) -> None:
        self.path.write_text("former\n")
        failing = mock.Mock(side_effect=OSError)
        read_only = mock.patch.object(os, "access", return_value=False)
        for step, broken, text in (
            ("a file the user may not write", read_only, "new\n"),
            ("the text", contextlib.nullcontext(), "half\n\ud800"),
            ("the mode", mock.patch.object(os, "chmod", failing), "new\n"),
            ("the replacement", mock.patch.object(os, "replace", failing), "new\n"),
        ):
            with self.subTest(step):
                with broken, self.assertRaises((OSError, UnicodeEncodeError, layout.LayoutError)):
                    layout.write_whole(self.path, text)
                self.assertEqual(self.path.read_text(), "former\n")
                self.assertEqual(os.listdir(self.dir), ["file"])

    def test_a_file_keeps_its_mode_or_takes_the_one_given_and_a_new_file_the_umasks(self) -> None:
        self.addCleanup(os.umask, os.umask(0o027))
        layout.write_whole(self.path, "new\n")
        self.assertEqual(self.mode(), 0o640)
        self.path.chmod(0o755)
        layout.write_whole(self.path, "second\n")
        self.assertEqual((self.mode(), self.path.read_text()), (0o755, "second\n"))
        layout.write_whole(self.path, "third\n", 0o600)
        self.assertEqual(self.mode(), 0o600)

    def test_a_link_stays_and_its_target_holds_the_text(self) -> None:
        (self.dir / "folder").mkdir()
        target = self.dir / "folder" / "target"
        self.path.symlink_to("folder/target")
        for text in ("new\n", "second\n"):
            layout.write_whole(self.path, text)
            self.assertEqual(os.readlink(self.path), "folder/target")
            self.assertEqual(target.read_text(), text)


class GitLockTest(unittest.TestCase):
    """git.git beside another process that holds one of git's locks."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-layout.")).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        git("init", "-q", "-b", "main", cwd=self.dir)
        self.commit("start")
        # A language git translates its messages to, where the machine holds it.
        env = mock.patch.dict(os.environ, dict(ENV, LC_ALL="de_DE.UTF-8"), clear=True)
        env.start()
        self.addCleanup(env.stop)

    def commit(self, text: str) -> None:
        (self.dir / "yarn.lock").write_text(f"{text}\n")
        git("add", "-A", cwd=self.dir)
        git("commit", "-q", "-m", text, cwd=self.dir)

    def test_a_command_waits_for_a_lock_another_process_holds_and_fails_with_gits_message_where_it_stays(
        self,
    ) -> None:
        for name, command in (
            ("config", ("config", "core.name", "value")),
            ("index", ("reset", "-q", "--hard")),
            ("refs/heads/feat", ("update-ref", "refs/heads/feat", "HEAD")),
        ):
            held = self.dir / ".git" / f"{name}.lock"
            with self.subTest(name):
                held.touch()
                with mock.patch("time.sleep") as sleep:
                    with self.assertRaisesRegex(kit_git.Failure, f"lock.*{name}|{name}.*lock"):
                        kit_git.git(*command, cwd=self.dir)
                self.assertEqual(
                    [call.args[0] for call in sleep.call_args_list], [*kit_git.LOCK_WAITS]
                )
                with mock.patch("time.sleep", side_effect=lambda _: held.unlink()) as sleep:
                    kit_git.git(*command, cwd=self.dir)
                sleep.assert_called_once()

    def hook(self, name: str, lock: Path) -> None:
        """A hook that fails with git's message for a held lock."""
        path = self.dir / ".git" / "hooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\necho \"Unable to create '{lock}': File exists\" >&2\nexit 1\n")
        path.chmod(0o755)

    def test_a_failure_that_names_no_held_lock_runs_once(self) -> None:
        git("switch", "-q", "-c", "other", cwd=self.dir)
        self.commit("theirs")
        git("switch", "-q", "main", cwd=self.dir)
        self.commit("ours")
        for command in (
            ("merge", "-q", "other"),
            ("fetch", "-q", str(self.dir / "gone.lock"), "main"),
            ("update-ref", "refs/heads/main", "other", "other"),
            ("branch", "main/sub"),
        ):
            with self.subTest(command[0]), mock.patch("time.sleep") as sleep:
                with self.assertRaises(kit_git.Failure):
                    kit_git.git(*command, cwd=self.dir)
                sleep.assert_not_called()

    def test_a_failing_hook_that_prints_a_lock_runs_once(self) -> None:
        git("switch", "-q", "-c", "other", cwd=self.dir)
        git("commit", "-q", "--allow-empty", "-m", "theirs", cwd=self.dir)
        git("switch", "-q", "main", cwd=self.dir)
        remote = self.dir / "remote"
        git("init", "-q", "--bare", str(remote), cwd=self.dir)
        own = self.dir / ".git" / "index.lock"
        for name, lock, command in (
            ("pre-commit", own, ("commit", "-q", "--allow-empty", "-m", "ours")),
            ("pre-push", own, ("push", "-q", str(remote), "main")),
            ("pre-merge-commit", remote / "index.lock", ("merge", "-q", "--no-ff", "other")),
        ):
            self.hook(name, lock)
            with self.subTest(name), mock.patch("time.sleep") as sleep:
                with self.assertRaisesRegex(kit_git.Failure, str(lock)):
                    kit_git.git(*command, cwd=self.dir)
                sleep.assert_not_called()

    def test_a_fetch_runs_again_where_another_moved_its_ref(self) -> None:
        tools = self.dir / "tools"
        tools.mkdir()
        stub = tools / "git"
        moved = "error: cannot lock ref 'refs/remotes/origin/main': is at 1 but expected 2"
        stub.write_text(
            f"#!/bin/sh\n[ ! -e {tools}/moved ] || exit 0\n"
            f': >{tools}/moved\necho "{moved}" >&2\nexit 1\n'
        )
        stub.chmod(0o755)
        path = f"{tools}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.dict(os.environ, PATH=path), mock.patch("time.sleep") as sleep:
            kit_git.git("fetch", "-q", "origin", cwd=self.dir)
        sleep.assert_called_once()

    def test_a_later_run_refused_for_what_the_first_half_did_still_names_the_lock(self) -> None:
        held = self.dir / ".git" / "HEAD.lock"
        held.touch()
        with mock.patch("time.sleep", side_effect=lambda _: held.unlink()):
            with self.assertRaises(kit_git.Failure) as caught:
                kit_git.git("switch", "-q", "-c", "feat", cwd=self.dir)
        self.assertIn(str(held), str(caught.exception))
        self.assertIn("'feat' already exists", str(caught.exception))

    def test_git_keeps_the_locale_but_for_the_language_of_its_messages(self) -> None:
        self.assertEqual(
            kit_git.english(
                {"LC_ALL": "de_DE.UTF-8", "LC_CTYPE": "C", "LANG": "C", "PATH": "/bin"}
            ),
            {"LANG": "de_DE.UTF-8", "LC_MESSAGES": "C", "PATH": "/bin"},
        )


class Refusing(BaseHTTPRequestHandler):
    """Answers each request with 401, asking for a password."""

    def do_GET(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", "Basic")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


class RemoteUrlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="epicycle-remote-url."))
        self.addCleanup(shutil.rmtree, self.dir)
        env = {
            **os.environ,
            "HOME": str(self.dir),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
        }
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_remotes_url_is_read_without_the_user_part_the_config_or_an_insteadof_gives_it(
        self,
    ) -> None:
        kit_git.git("init", "-q", cwd=self.dir)
        kit_git.git("remote", "add", "origin", "https://a:s3cret@example.com/r", cwd=self.dir)
        kit_git.git("remote", "add", "short", "x:r", cwd=self.dir)
        kit_git.git("config", "url.https://a:s3cret@example.com/.insteadOf", "x:", cwd=self.dir)
        bare = "https://example.com/r"
        for args in (
            ("remote", "get-url", "origin"),
            ("remote", "get-url", "short"),
            ("ls-remote", "--get-url", "x:r"),
        ):
            with self.subTest(args=args):
                self.assertEqual(kit_git.git(*args, cwd=self.dir), bare)
                self.assertEqual(kit_git.read_git(*args, cwd=self.dir), bare)
        self.assertEqual(provider.origin_url(self.dir), bare)

    def test_a_refused_login_prints_the_url_without_its_user_part(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), Refusing)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host = f"127.0.0.1:{server.server_port}"
        url = f"http://alice@{host}/kit.git"  # git names the user it lacks a password for
        reads: dict[str, Callable[[], object]] = {
            "git": lambda: kit_git.git("ls-remote", url, cwd=self.dir),
            "sync": lambda: sync.ls_remote(self.dir, url),
            "launcher": lambda: launcher.Releases(remote=url).tags(),
            "install": lambda: install.git("ls-remote", url, cwd=self.dir),
        }
        for name, read in reads.items():
            with self.subTest(name):
                with self.assertRaises(Exception) as raised:
                    read()
                said = str(raised.exception)
                self.assertIn(f"http://{host}/kit.git", said)
                self.assertIn(f"'http://{host}'", said)
                self.assertNotIn("alice", said)

    def test_a_kit_remote_without_releases_is_named_without_its_user_part(self) -> None:
        kit = self.dir / "kit"
        kit_git.git("init", "-q", "--bare", str(kit), cwd=self.dir)
        kit_git.git(
            "config",
            "--file",
            ".gitconfig",
            f"url.{kit}.insteadOf",
            "https://s3cret@example.com/k",
            cwd=self.dir,
        )
        os.environ["GIT_CONFIG_GLOBAL"] = str(self.dir / ".gitconfig")
        os.environ["EPICYCLE_REMOTE"] = "https://s3cret@example.com/k"
        os.environ["EPICYCLE_CACHE"] = str(self.dir / "cache")
        releases = install.Releases()
        for read in (
            releases.newest,
            lambda: releases.resolve("v1.0.0"),
            lambda: install.newest_release(releases, []),
        ):
            with self.assertRaisesRegex(Exception, "^https://example.com/k has no"):
                read()


if __name__ == "__main__":
    unittest.main()
