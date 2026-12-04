"""lib/epicycle/layout.py and the workspace config: checkout paths from a branch and task, the
place and kind of a directory in throwaway workspaces built with git worktree, and the commands
each checkout runs.

Case workspaces, from tests/fixtures/workspace/epicycle.json: one repo, app; several repos, app,
lib and docs, app holding its own epicycle.json.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "workspace" / "epicycle.json").read_text())

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config, layout  # noqa: E402

ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", XDG_CONFIG_HOME=os.devnull,
           GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
           GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True)


def workspace_config(repos):
    return dict(FIXTURE, repos={name: FIXTURE["repos"][name] for name in repos})


def write_workspace(root, data):
    root.mkdir(parents=True, exist_ok=True)
    (root / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
    return config.load_workspace(root)


def build(root, repos):
    """A workspace of repos, each a primary on main, a feature worktree of feat/data and a task
    worktree 1.1 of task/feat/data/1.1; with several repos, lib is a peer in both folders."""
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
        feature, task = layout.path(ws, repo, "feat/data"), layout.path(ws, repo, "feat/data", "1.1")
        if repo == "lib":
            for peer in (feature, task):
                git("worktree", "add", "-q", "--detach", "--lock", "--reason", layout.PEER_LOCK, str(peer), "main",
                    cwd=primary)
        else:
            git("worktree", "add", "-q", "-b", "feat/data", str(feature), cwd=primary)
            git("worktree", "add", "-q", "-b", "task/feat/data/1.1", str(task), "feat/data", cwd=primary)
    return ws


def off_layout_worktrees(folder):
    """{shape: (workspace root, linked worktree of app off the layout's places)} in folder: inside
    the primary checkout, as an agent CLI places its own worktrees; elsewhere in a one-repo
    workspace; under a top-level dot folder; in a two-repo workspace, a feature folder holding the
    worktree itself."""
    out = {}
    for shape, repos, rel, branch in (("inside the primary", ["app"], "main/.wt/in", "feat/in"),
                                      ("off-layout, one repo", ["app"], "odd/place", "feat/odd"),
                                      ("under a dot folder", ["app"], ".wts/dot", "fix/dot"),
                                      ("off-layout, two repos", ["app", "lib"], "fix-b", "fix/b")):
        ws = build(folder / shape.replace(" ", "-").replace(",", ""), repos)
        worktree = ws.root / rel
        git("worktree", "add", "-q", "-b", branch, str(worktree), cwd=layout.path(ws, "app"))
        out[shape] = (ws.root, worktree)
    return out


def place(directory):
    found = layout.locate(directory)
    return (found.workspace.root, found.repo, found.kind, found.folder, found.task, found.root)


class LayoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="epicycle-layout.")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ws = self.tmp / "ws"

    # --- paths ------------------------------------------------------------------------------

    def test_the_layout_puts_a_one_repo_workspace_s_feature_at_the_branch_folder_and_its_task_under_tasks(self):
        ws = write_workspace(self.ws, workspace_config(["app"]))
        self.assertEqual(layout.path(ws, "app"), self.ws / "main")
        self.assertEqual(layout.path(ws, "app", "feat/data"), self.ws / "feat-data")
        self.assertEqual(layout.path(ws, "app", "feat/data/tables"), self.ws / "feat-data-tables")
        self.assertEqual(layout.path(ws, "app", "feat/data", "1.1"), self.ws / ".tasks" / "feat-data" / "1.1")

    def test_the_layout_refuses_a_repo_or_branch_folder_named_plans(self):
        ws = write_workspace(self.ws, workspace_config(["app"]))
        with self.assertRaisesRegex(layout.LayoutError, r"'\.plans'"):
            layout.path(ws, "app", ".plans")
        with self.assertRaisesRegex(layout.LayoutError, r"'\.plans'"):
            layout.path(ws, "app", ".plans", "1.1")
        data = workspace_config(["app"])
        data["repos"][".plans"] = {"origin": "https://example.invalid/notes.git"}
        with self.assertRaisesRegex(config.ConfigError, r"repos holds '\.plans'"):
            write_workspace(self.ws, data)

    def test_the_layout_puts_a_several_repo_workspace_s_checkouts_one_level_down_under_the_repo_s_name(self):
        ws = write_workspace(self.ws, workspace_config(["app", "lib"]))
        self.assertEqual(layout.path(ws, "lib"), self.ws / "main" / "lib")
        self.assertEqual(layout.path(ws, "lib", "feat/data"), self.ws / "feat-data" / "lib")
        self.assertEqual(layout.path(ws, "app", "feat/data", "1.1"), self.ws / ".tasks" / "feat-data" / "1.1" / "app")
        with self.assertRaisesRegex(layout.LayoutError, "no repo 'web'"):
            layout.path(ws, "web", "feat/data")

    # --- places and kinds -------------------------------------------------------------------

    def test_the_layout_names_the_workspace_repo_kind_and_branch_folder_of_a_directory_in_each_kind_of_checkout(self):
        one = self.tmp / "one"
        build(one, ["app"])
        self.assertEqual(place(one / "main" / "src"), (one, "app", "primary", "main", None, one / "main"))
        self.assertEqual(place(one / "feat-data" / "src"),
                         (one, "app", "feature", "feat-data", None, one / "feat-data"))
        task = one / ".tasks" / "feat-data" / "1.1"
        self.assertEqual(place(task / "src"), (one, "app", "task", "feat-data", "1.1", task))

        build(self.ws, ["app", "lib"])
        for directory, expected in [
            (self.ws / "main" / "lib" / "src", ("lib", "primary", "main", None, self.ws / "main" / "lib")),
            (self.ws / "feat-data" / "app", ("app", "feature", "feat-data", None, self.ws / "feat-data" / "app")),
            (self.ws / "feat-data" / "lib" / "src", ("lib", "peer", "feat-data", None, self.ws / "feat-data" / "lib")),
        ]:
            self.assertEqual(place(directory), (self.ws, *expected), directory)

        for directory in (self.ws, self.ws / ".plans", self.ws / ".tasks", self.ws / "feat-data"):
            directory.mkdir(exist_ok=True)
            found = layout.locate(directory)
            self.assertEqual((found.workspace.root, found.repo, found.kind, found.root),
                             (self.ws, None, None, None), directory)
        self.assertIsNone(layout.locate(self.tmp))

    def test_the_layout_tells_a_peer_in_a_task_folder_from_the_task_s_own_worktree_by_its_lock(self):
        build(self.ws, ["app", "lib"])
        folder = self.ws / ".tasks" / "feat-data" / "1.1"
        self.assertEqual(place(folder / "app" / "src"), (self.ws, "app", "task", "feat-data", "1.1", folder / "app"))
        self.assertEqual(place(folder / "lib" / "src"), (self.ws, "lib", "peer", "feat-data", "1.1", folder / "lib"))
        git("worktree", "unlock", str(folder / "lib"), cwd=self.ws / "main" / "lib")
        self.assertEqual(layout.locate(folder / "lib").kind, "task")

    def test_the_layout_names_a_worktree_locked_for_another_reason_by_its_place(self):
        build(self.ws, ["app", "lib"])
        primary = self.ws / "main" / "app"
        git("worktree", "lock", "--reason", "on a removable drive", str(self.ws / "feat-data" / "app"), cwd=primary)
        git("worktree", "lock", str(self.ws / ".tasks" / "feat-data" / "1.1" / "app"), cwd=primary)
        self.assertEqual(layout.locate(self.ws / "feat-data" / "app").kind, "feature")
        self.assertEqual(layout.locate(self.ws / ".tasks" / "feat-data" / "1.1" / "app").kind, "task")

    def test_the_layout_names_a_feature_worktree_with_a_detached_head_a_feature(self):
        build(self.ws, ["app", "lib"])
        git("checkout", "-q", "--detach", cwd=self.ws / "feat-data" / "app")
        self.assertEqual(layout.locate(self.ws / "feat-data" / "app" / "src").kind, "feature")

    def test_the_layout_follows_a_relative_gitdir_path_in_a_worktree_s_git_file(self):
        build(self.ws, ["app", "lib"])
        peer = self.ws / ".tasks" / "feat-data" / "1.1" / "lib"
        gitdir = Path((peer / ".git").read_text().split(":", 1)[1].strip())
        (peer / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, peer)}\n")
        git("rev-parse", "--git-dir", cwd=peer)
        self.assertEqual(layout.locate(peer / "src").kind, "peer")

    def test_the_layout_names_a_checkout_s_kind_while_git_is_absent_from_path(self):
        build(self.ws, ["app", "lib"])
        folder = self.ws / ".tasks" / "feat-data" / "1.1"
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); from epicycle import layout; "
                 "print(' '.join(layout.locate(d).kind for d in sys.argv[2:]))")
        empty = self.tmp / "empty-path"
        empty.mkdir()
        result = subprocess.run(
            [sys.executable, "-c", probe, str(ROOT / "lib"), str(self.ws / "main" / "app"),
             str(self.ws / "feat-data" / "app"), str(folder / "app"), str(folder / "lib")],
            env=dict(ENV, PATH=str(empty)), capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.split(), ["primary", "feature", "task", "peer"])

    def test_the_layout_names_a_linked_worktree_off_its_places_a_feature_worktree_of_its_repo_rooted_at_its_own_folder(self):
        for shape, (ws, worktree) in off_layout_worktrees(self.tmp).items():
            with self.subTest(shape):
                (worktree / "src" / "deep").mkdir()
                self.assertEqual(place(worktree / "src" / "deep"), (ws, "app", "feature", None, None, worktree))
                primary = ws / "main" / ("app" if (ws / "main" / "app").is_dir() else "")
                self.assertEqual(layout.locate(primary / "src").root, primary.resolve())
                self.assertEqual(layout.locate(primary / "src").kind, "primary")

    def test_the_layout_gives_no_kind_to_a_clone_a_submodule_or_a_separate_git_dir_checkout_in_a_workspace(self):
        build(self.ws, ["app"])
        clone, separate = self.ws / "tmp" / "foo", self.ws / "tmp" / "sep"
        git("clone", "-q", str(self.ws / "main"), str(clone), cwd=self.tmp)
        git("clone", "-q", "--separate-git-dir", str(self.tmp / "sep.git"), str(self.ws / "main"), str(separate),
            cwd=self.tmp)
        git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.ws / "main"), "sub",
            cwd=self.ws / "main")
        for checkout in (clone, separate, self.ws / "main" / "sub"):
            with self.subTest(checkout=checkout.name):
                self.assertEqual(place(checkout / "src"), (self.ws, None, None, None, None, checkout))
        (self.ws / ".scratch").mkdir()
        git("clone", "-q", str(self.ws / "main"), str(self.ws / ".scratch" / "foo"), cwd=self.tmp)
        self.assertIsNone(layout.locate(self.ws / ".scratch" / "foo").root)

    def test_the_layout_lists_each_linked_worktree_of_a_primary_checkout_wherever_it_sits(self):
        for shape, (ws, worktree) in off_layout_worktrees(self.tmp).items():
            with self.subTest(shape):
                primary = ws / "main" / ("app" if (ws / "main" / "app").is_dir() else "")
                self.assertIn(worktree, layout.linked_worktrees(primary))

    def test_the_layout_names_any_other_linked_worktree_under_tasks_a_task(self):
        build(self.ws, ["app"])
        worktree = self.ws / ".tasks" / "loose"
        git("worktree", "add", "-q", "-b", "feat/loose", str(worktree), cwd=self.ws / "main")
        self.assertEqual(place(worktree / "src"), (self.ws, "app", "task", None, None, worktree))

    def test_the_layout_names_the_move_into_the_workspace_of_a_linked_worktree_outside_it(self):
        build(self.ws, ["app", "lib"])
        outside = self.tmp / "beside"
        git("worktree", "add", "-q", "-b", "fix/b", str(outside), cwd=self.ws / "main" / "app")
        self.assertEqual(layout.worktree_move(outside),
                         f"git worktree move {outside} {self.ws / 'fix-b' / 'app'}")
        git("checkout", "-q", "--detach", cwd=outside)
        self.assertEqual(layout.worktree_move(outside),
                         f"git worktree move {outside} {self.ws / '<branch folder>' / 'app'}")
        for inside in (self.ws / "feat-data" / "app", self.ws / "main" / "app"):
            self.assertIsNone(layout.worktree_move(inside), inside)

    def test_the_layout_lists_every_checkout_of_a_workspace_with_its_place(self):
        build(self.ws, ["app", "lib"])
        (self.ws / ".plans" / "notes").mkdir(parents=True)
        task = self.ws / ".tasks" / "feat-data" / "1.1"
        listed = [(p.repo, p.kind, p.folder, p.task, p.root) for p in layout.checkouts(config.load_workspace(self.ws))]
        self.assertEqual(sorted(listed, key=lambda p: str(p[4])), sorted([
            ("app", "task", "feat-data", "1.1", task / "app"),
            ("lib", "peer", "feat-data", "1.1", task / "lib"),
            ("app", "feature", "feat-data", None, self.ws / "feat-data" / "app"),
            ("lib", "peer", "feat-data", None, self.ws / "feat-data" / "lib"),
            ("app", "primary", "main", None, self.ws / "main" / "app"),
            ("lib", "primary", "main", None, self.ws / "main" / "lib"),
        ], key=lambda p: str(p[4])))

    def test_a_fixture_workspace_inside_a_checkout_is_no_workspace(self):
        repo = self.tmp / "repo"
        (repo / "fixtures").mkdir(parents=True)
        git("init", "-q", cwd=repo)
        for folder in (repo, repo / "fixtures"):
            (folder / "epicycle.json").write_text(json.dumps(FIXTURE))
            self.assertIsNone(layout.locate(folder), folder)
        kit_fixture = ROOT / "tests" / "fixtures" / "workspace"
        self.assertNotEqual(layout.find_workspace(kit_fixture), kit_fixture)

    def test_a_workspace_inside_an_unrelated_git_repo_is_found(self):
        home = self.tmp / "home"
        home.mkdir()
        git("init", "-q", cwd=home)
        ws = home / "code" / "ws"
        build(ws, ["app", "lib"])
        found = layout.locate(ws / "feat-data" / "app" / "src")
        self.assertEqual((found.workspace.root, found.repo, found.kind), (ws, "app", "feature"))
        one = home / "one"
        build(one, ["app"])
        self.assertEqual(layout.locate(one / "main").kind, "primary")

    def test_a_folder_holding_a_workspace_config_but_no_primary_checkout_is_no_workspace(self):
        for repos in (["app"], ["app", "lib"]):
            folder = self.tmp / "-".join(repos)
            write_workspace(folder, workspace_config(repos))
            (folder / "main" / "app").mkdir(parents=True)
            self.assertIsNone(layout.locate(folder / "main" / "app"), repos)

    def test_a_workspace_candidate_whose_epicycle_json_fails_to_parse_is_refused_naming_the_file(self):
        self.ws.mkdir()
        (self.ws / "epicycle.json").write_text('{"repos": {},}')
        with self.assertRaisesRegex(layout.LayoutError, f"{self.ws / 'epicycle.json'} is not valid JSON"):
            layout.locate(self.ws)

    def test_a_workspace_candidate_whose_repos_is_no_non_empty_object_is_refused_naming_the_file(self):
        build(self.ws, ["app"])
        for repos in (1, ["app"], {}):
            (self.ws / "epicycle.json").write_text(json.dumps({"repos": repos}))
            with self.subTest(repos=repos), self.assertRaisesRegex(
                    layout.LayoutError, f"{self.ws / 'epicycle.json'}: repos must be a non-empty object"):
                layout.locate(self.ws / "main")

    def test_the_layout_refuses_a_branch_folder_named_main_which_the_primary_takes(self):
        ws = write_workspace(self.ws, workspace_config(["app"]))
        with self.assertRaisesRegex(layout.LayoutError, "'main'"):
            layout.path(ws, "app", "main")

    # --- the workspace config ---------------------------------------------------------------

    def test_a_checkout_holding_epicycle_json_takes_its_own_commands_one_without_takes_the_workspace_s_entry_for_its_repo(self):
        ws = write_workspace(self.ws, FIXTURE)
        for repo in ("app", "lib", "docs"):
            layout.path(ws, repo).mkdir(parents=True)
        (layout.path(ws, "app") / "epicycle.json").write_text(json.dumps({"check": "make app-check"}))
        ws.repos["app"]["check"] = "make workspace-check"
        own = config.checkout_commands(ws, "app", layout.path(ws, "app"))
        self.assertEqual(own.check_commit, "make app-check")
        entry = config.checkout_commands(ws, "lib", layout.path(ws, "lib"))
        self.assertEqual((entry.check_commit, entry.check_merge), ("make lib-check", "make lib-check"))
        self.assertIsNone(config.checkout_commands(ws, "docs", layout.path(ws, "docs")))

    def test_a_workspace_config_with_an_unknown_field_or_an_unknown_check_or_checkout_key_is_refused_naming_it(self):
        cases = [
            (dict(FIXTURE, peers=["lib"]), "unknown field 'peers'; the workspace's epicycle.json holds repos, version, commit"),
            (dict(FIXTURE, repos={"lib": {"origin": "u", "upstream": "v"}}), "unknown field 'repos.lib.upstream'"),
            (dict(FIXTURE, repos={"lib": {"origin": "u", "check": {"commit": "true", "lint": "x"}}}),
             "unknown field 'repos.lib.check.lint'; check holds commit, merge"),
            (dict(FIXTURE, repos={"lib": {"origin": "u", "checkout": {"clean": "x"}}}),
             "unknown field 'repos.lib.checkout.clean'; checkout holds setup, teardown, prune"),
            (dict(FIXTURE, repos={"lib": {"origin": "u", "check": {"merge": "x"}}}), "repos.lib.check.commit is required"),
        ]
        for data, named in cases:
            with self.subTest(named=named), self.assertRaises(config.ConfigError) as raised:
                write_workspace(self.ws, data)
            self.assertIn(named, str(raised.exception))

    def test_a_workspace_pin_breaking_its_shape_is_refused_naming_it(self):
        cases = [
            (dict(FIXTURE, version=""), "version must be a non-empty string"),
            (dict(FIXTURE, commit=1), "commit must be a non-empty string"),
            ({"repos": FIXTURE["repos"], "commit": "c"}, "commit takes the version it belongs to"),
            (dict(FIXTURE, version="main", commit="c"), "version main runs the kit's primary checkout and takes no commit"),
        ]
        for data, named in cases:
            with self.subTest(named=named), self.assertRaises(config.ConfigError) as raised:
                write_workspace(self.ws, data)
            self.assertIn(named, str(raised.exception))
        self.assertEqual(write_workspace(self.ws, dict(FIXTURE, version="main")).version, "main")

    def test_a_repo_name_opening_with_a_dot_or_holding_a_slash_or_backslash_is_refused(self):
        for name in (".git", ".hidden", "a/b", "a\\b", ""):
            with self.subTest(name=name), self.assertRaisesRegex(config.ConfigError, "names no repo folder"):
                write_workspace(self.ws, dict(FIXTURE, repos={name: {"origin": "u"}}))

    def test_the_commands_of_a_repo_the_workspace_lacks_are_refused_naming_it(self):
        ws = write_workspace(self.ws, FIXTURE)
        with self.assertRaisesRegex(config.ConfigError, "no repo 'web'"):
            config.checkout_commands(ws, "web", self.ws / "main" / "web")

    def test_a_repos_entry_without_origin_is_refused_naming_the_repo(self):
        with self.assertRaisesRegex(config.ConfigError, r"repos\.lib\.origin is required"):
            write_workspace(self.ws, dict(FIXTURE, repos={"app": FIXTURE["repos"]["app"], "lib": {"check": "true"}}))


if __name__ == "__main__":
    unittest.main()
