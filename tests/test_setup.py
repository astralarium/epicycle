"""epc setup (bin/epc, lib/epicycle/setup.py): its questions and its plan, outside a workspace and in
one.

Each test builds a folder or a workspace in a temporary directory, its repos cloned from local bare
remotes, and runs epc setup against the GitHub stub (tests/hoststub.py), a stub gh first on PATH. A
workspace pins the fixture kit's v0.9.0, served beside v0.10.0 (test_epicycle).
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import shlex
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import test_epicycle
from hoststub import HostStub
from test_clone import snapshot
from test_epicycle import ENV, EPC, ROOT, KitTest, commit, git, git_reporting, run

from epicycle import launcher  # noqa: E402  (test_epicycle puts lib on sys.path)

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config, layout, provider, setup, worktree  # noqa: E402

GITHUB_URL = "https://github.com/alice/app.git"
CLOSING = "Ask the user all of them in one message, then run epc setup --plan <flags>."
PLAN_CLOSING = "Show the user this plan; once they confirm, run "
READY = "ready: epc doctor passes and no adoption is under way; nothing to do"


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-setup-test.")).resolve()
    test_epicycle.setUpModule()


def tearDownModule():
    shutil.rmtree(TMP)
    test_epicycle.tearDownModule()


class FolderTest(unittest.TestCase):
    """A folder under outside/ and the GitHub stub, its gh first on PATH."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        tools = self.dir / "tools"
        tools.mkdir()
        self.host.cli(tools)
        self.env = dict(ENV, **self.host.env(), PATH=f"{tools}:{ENV['PATH']}", EPICYCLE_CACHE=str(self.dir / "cache"),
                        EPICYCLE_REMOTE=str(self.dir / "absent.git"))
        self.outside = self.dir / "outside"
        self.outside.mkdir()

    def remote(self, name="app"):
        """A bare remote of a project name on main."""
        source = Path(tempfile.mkdtemp(dir=self.dir)) / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        git("add", "-A", cwd=source)
        git("commit", "-qm", "chore: start", cwd=source)
        remote = source.parent / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, remote, cwd=self.dir)
        return remote

    def checkout(self, path, name="app", origin=None):
        """A clone of name's remote at path; origin, where given, its origin URL."""
        run("git", "clone", "-q", self.remote(name), path, cwd=self.dir)
        if origin:
            git("remote", "set-url", "origin", origin, cwd=path)
        return path

    def folder(self, name, **files):
        """A folder under outside holding files, name -> text."""
        path = self.outside / name
        path.mkdir()
        for file, text in files.items():
            (path / file).write_text(text)
        return path

    def run_setup(self, *args, cwd, env=None):
        return run(EPC, "setup", *args, cwd=cwd, env=env or self.env, check=False)

    def setup(self, *args, cwd):
        result = self.run_setup(*args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def refused(self, *args, cwd):
        result = self.run_setup(*args, cwd=cwd)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def questions(self, out):
        """The numbered questions' lines of plain setup's output."""
        return [line.strip() for line in out.splitlines() if line[:3].strip().rstrip(".").isdigit()]


class SetupTest(FolderTest):
    def test_epc_setup_refuses_a_git_below_the_floor_in_each_mode_naming_the_floor(self):
        env = git_reporting(self.dir / "old-git", self.env)
        for mode in ([], ["--plan"], ["--apply"]):
            with self.subTest(mode=mode):
                result = self.run_setup(*mode, cwd=self.outside, env=env)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stderr, "epc setup: needs git 2.39 or later; found git 2.38.1\n")

    def test_epc_doctor_and_the_guard_run_with_a_git_below_the_floor(self):
        env = git_reporting(self.dir / "old-git", self.env)
        ws = self.folder("ws")
        (ws / "epicycle.json").write_text(json.dumps({"repos": {}}))
        result = run(EPC, "doctor", cwd=ws, env=env, check=False)
        self.assertIn("epc doctor: needs git 2.39 or later; found git 2.38.1\n", result.stderr)
        self.assertRegex(result.stderr, r"epc doctor: [0-9]+ failed\n$")
        result = run(EPC, "guard", "--cwd", ws, "--", "git status", cwd=ws, env=env, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_epc_setup_prints_its_questions_as_one_block_each_with_its_default_and_flag_and_asks_for_one_message(self):
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        lines = self.setup(cwd=folder).splitlines()
        start = lines.index("Questions:")
        block = lines[start + 1:-1]
        self.assertEqual(lines[-1], CLOSING)
        self.assertEqual([line.strip().split(".")[0] for line in block], [str(n) for n in range(1, len(block) + 1)])
        for line in block:
            with self.subTest(line=line):
                self.assertRegex(line, r"^  [0-9]+\. .+\. Default: .+\. Flag: --[a-z-]+")

    def test_epc_setup_in_a_folder_with_no_entry_asks_for_the_url_and_epc_setup_plan_names_epc_clone_with_dir_dot(self):
        folder = self.folder("empty")
        questions = self.questions(self.setup(cwd=folder))
        self.assertTrue(questions[0].startswith("1. The URL of the repo to clone into this folder."), questions)
        self.assertTrue(questions[0].endswith("Flag: --url <url>"), questions)
        out = self.setup("--plan", "--url", GITHUB_URL, cwd=folder)
        self.assertIn(f"  clone {GITHUB_URL} to {folder / 'main' / 'app'}; {folder} becomes the workspace: "
                      f"epc clone {GITHUB_URL} --dir .\n", out)
        self.assertEqual(self.refused("--plan", cwd=folder),
                         f"epc setup: {folder} is a folder with no entry; name the repo to clone: --url <url>\n")

    def test_epc_setup_plan_in_a_folder_of_dotfiles_alone_names_epc_clone_into_the_repos_name(self):
        folder = self.folder("dots", **{".env": "x\n", ".editorconfig": "root = true\n"})
        self.assertIn("Default: none; required. Flag: --commit <path>,...", self.setup(cwd=folder))
        out = self.setup("--plan", "--url", GITHUB_URL, cwd=folder)
        self.assertIn(f"  clone {GITHUB_URL} to {folder / 'app' / 'main' / 'app'}; {folder / 'app'} becomes the "
                      f"workspace: epc clone {GITHUB_URL}\n", out)
        self.assertIn(f"  open a new agent session at {folder / 'app'} and run: epc setup --apply --url {GITHUB_URL} "
                      "--adopt none\n", out)

    def test_epc_setup_plan_reads_a_url_not_yet_cloned_on_the_host_and_offers_no_adoption_for_a_fork_a_repo_whose_default_branch_holds_epicycle_json_or_a_repo_the_user_cannot_write_to(self):
        self.host.repo("alice/app")
        self.host.repo("alice/fork", fork=True)
        self.host.repo("alice/done")
        self.host.file("alice/done", "epicycle.json", "{}")
        self.host.repo("bob/theirs", push=False)
        cases = {"app": None, "fork": "a guest and a fork; no adoption offer",
                 "done": "adopted: its default branch main holds epicycle.json",
                 "theirs": "a guest the user cannot write to; no adoption offer"}
        for name, reason in cases.items():
            with self.subTest(name=name):
                folder = self.folder(name)
                url = f"https://github.com/{'bob' if name == 'theirs' else 'alice'}/{name}.git"
                out = self.setup("--plan", "--url", url, cwd=folder)
                self.assertIn(f"  {name} ({url}): {reason or 'adoptable'}\n", out)
                closing = out.splitlines()[-1]
                self.assertTrue(closing.endswith(f"--adopt {name if reason is None else 'none'}"), closing)
                if reason:
                    self.assertIn(f"--adopt {name}: {reason}; drop it",
                                  self.refused("--plan", "--url", url, "--adopt", name, cwd=folder))
        self.assertIn("/repos/alice/done/contents/epicycle.json?ref=main", self.host.requests)

    def test_epc_setup_asks_no_check_for_a_repo_not_yet_cloned(self):
        self.host.repo("alice/app")
        folder = self.folder("empty")
        self.assertNotIn("--check", self.setup(cwd=folder))
        self.assertNotIn("--check", self.setup("--plan", "--url", GITHUB_URL, cwd=folder))
        self.assertIn("takes no --check",
                      self.refused("--plan", "--url", GITHUB_URL, "--check", "app=make test", cwd=folder))

    def test_epc_setup_in_a_folder_of_files_without_a_url_asks_for_a_new_repo_its_visibility_the_first_commits_paths_adoption_and_the_check(self):
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        flags = [line.rpartition("Flag: ")[2] for line in self.questions(self.setup(cwd=folder))]
        self.assertEqual(flags, ["--url <url>", "--create <owner>/<name>", "--visibility public|private|internal",
                                 "--commit <path>,...", "--adopt <repo>,...|none", "--check proj=<command>",
                                 "--checkout-setup proj=<command>"])
        questions = self.questions(self.setup(cwd=folder))
        self.assertIn("Default: alice/proj.", questions[1])
        self.assertIn("Default: private.", questions[2])
        self.assertIn("Default: proj, or with --url the cloned repo where adoptable.", questions[4])

    def test_epc_setups_default_first_commit_in_a_folder_holding_no_repo_lists_the_untracked_top_level_entries_gitignore_and_gitattributes_included_and_leaves_out_other_dotfiles_an_ignored_folder_and_a_nested_checkout(self):
        folder = self.folder("proj", **{"README.md": "# proj\n", ".gitignore": "build/\n", ".gitattributes": "* text\n",
                                        ".env": "SECRET=1\n"})
        for sub in ("src", "build", ".cache"):
            (folder / sub).mkdir()
            (folder / sub / "file").write_text("x\n")
        run("git", "init", "-q", "--separate-git-dir", self.dir / "vendor.git", folder / "vendor", cwd=self.dir)
        (folder / "vendor" / "file").write_text("x\n")
        self.assertEqual(setup.first_commit_paths(folder), [".gitattributes", ".gitignore", "README.md", "src"])
        questions = self.questions(self.setup(cwd=folder))
        self.assertIn("Default: .gitattributes,.gitignore,README.md,src.", questions[3])

    def test_epc_setup_plan_in_a_folder_of_checkouts_and_dotfiles_alone_prints_the_plan_of_epc_convert_worktrees_dry_run_in_place(self):
        folder = self.folder("project", **{".env": "x\n"})
        self.checkout(folder / "app")
        self.checkout(folder / "lib", "lib")
        dry = run(EPC, "convert", "--worktrees", "--dry-run", cwd=folder, env=self.env).stdout.splitlines()
        out = self.setup("--plan", cwd=folder)
        self.assertIn(f"found: {folder}, a folder of checkouts and dotfiles alone\n", out)
        self.assertIn("  convert in place: epc convert --worktrees\n", out)
        for line in dry[:-1]:
            with self.subTest(line=line):
                self.assertIn(f"  {line.removeprefix('epc: ')}\n", out)

    def test_epc_setup_in_a_folder_of_checkouts_and_other_files_asks_for_the_workspaces_folder_and_epc_setup_plan_names_dir(self):
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app")
        questions = self.questions(self.setup(cwd=folder))
        self.assertTrue(questions[0].endswith("Default: workspace. Flag: --dir <dir>"), questions)
        out = self.setup("--plan", "--dir", "ws", cwd=folder)
        self.assertIn("  convert: epc convert --worktrees app --dir ws\n", out)
        self.assertIn(f"  move {folder / 'app'} to {folder / 'ws' / 'main' / 'app'}\n", out)
        self.assertIn(f"  open a new agent session at {folder / 'ws'} and run: epc setup --apply --dir ws --adopt none\n",
                      out)

    def test_epc_setup_plan_in_a_lone_clone_prints_the_convert_plan_its_linked_worktrees_moves_included(self):
        app = self.checkout(self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        out = self.setup("--plan", cwd=app)
        self.assertIn(f"found: {app}, a lone clone\n", out)
        self.assertIn(f"  move {app} to {app / 'main' / 'app'}\n", out)
        self.assertIn(f"  move the linked worktree {beside} to {app / 'feat-beside' / 'app'}\n", out)

    def test_epc_setup_in_a_linked_worktree_outside_a_workspace_prints_epc_setup_in_its_primary_checkout(self):
        app = self.checkout(self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        for mode in ([], ["--plan"]):
            with self.subTest(mode=mode):
                self.assertEqual(self.setup(*mode, cwd=beside),
                                 f"found: {beside}, a linked worktree outside a workspace\n"
                                 f"Run setup in its primary checkout: cd {app} && epc setup\n")

    def test_epc_setup_in_a_checkout_without_origin_asks_for_a_new_repo_its_visibility_adoption_and_the_check(self):
        app = self.checkout(self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        out = self.setup(cwd=app)
        self.assertIn(f"found: {app}, a checkout without origin\n", out)
        flags = [line.rpartition("Flag: ")[2] for line in self.questions(out)]
        self.assertEqual(flags, ["--create <owner>/<name>", "--visibility public|private|internal",
                                 "--adopt <repo>,...|none", "--check app=<command>", "--checkout-setup app=<command>"])
        out = self.setup("--plan", cwd=app)
        self.assertIn("  create the private GitHub repo alice/app and push to it: gh repo create alice/app --source . "
                      "--push --private\n", out)
        self.assertIn(f"  move {app} to {app / 'main' / 'app'}\n", out)
        self.assertNotIn("refused", out)

    def test_epc_setup_prints_each_convert_refusal_with_its_fix_and_whose_fix_it_is(self):
        app = self.checkout(self.outside / "app")
        locked, merging = self.outside / "app-locked", self.outside / "app-merging"
        git("worktree", "add", "-q", "--lock", "-b", "feat/locked", locked, cwd=app)
        git("worktree", "add", "-q", "-b", "feat/merging", merging, cwd=app)
        head = git("rev-parse", "HEAD", cwd=app)
        (Path(git("rev-parse", "--absolute-git-dir", cwd=merging)) / "MERGE_HEAD").write_text(f"{head}\n")
        for mode in ([], ["--plan"]):
            with self.subTest(mode=mode):
                out = self.setup(*mode, cwd=app)
                self.assertIn(f"refused: the worktree {locked} is locked (added with --lock); unlock it: git -C {app} "
                              f"worktree unlock {locked}; then convert (the agent's fix)\n", out)
                self.assertIn(f"refused: the worktree {merging} is in the middle of a merge; finish or abort it, then "
                              "convert (the user's fix)\n", out)
                self.assertNotIn("Questions:", out)
                self.assertNotIn(PLAN_CLOSING, out)

    def test_epc_setup_prints_the_convert_refusal_of_a_bare_repo_in_a_folder_with_its_fix_and_whose_fix_it_is(self):
        dotted = self.folder("dotted", **{".env": "x\n"})
        mixed = self.folder("mixed")
        self.checkout(mixed / "app")
        for folder in (dotted, mixed):
            bare = folder / "core.git"
            run("git", "clone", "-q", "--bare", self.remote("core"), bare, cwd=self.dir)
            for mode in ([], ["--plan"]):
                with self.subTest(folder=folder.name, mode=mode):
                    out = self.setup(*mode, cwd=folder)
                    self.assertIn(f"refused: {bare} is a bare repo; convert it alone: epc convert --worktrees {bare} "
                                  "(the agent's fix)\n", out)
                    self.assertNotIn(PLAN_CLOSING, out)

    def test_epc_setup_in_a_subfolder_of_a_checkout_without_origin_names_the_new_repo_after_the_checkout(self):
        app = self.checkout(self.outside / "app")
        git("remote", "remove", "origin", cwd=app)
        sub = app / "sub"
        sub.mkdir()
        questions = self.questions(self.setup(cwd=sub))
        self.assertIn("Default: alice/app.", questions[0])
        self.assertTrue(questions[2].endswith("Flag: --adopt <repo>,...|none"), questions)
        self.assertIn("Default: app.", questions[2])
        out = self.setup("--plan", cwd=sub)
        self.assertIn(f"gh repo create alice/app --source {app} --push --private\n", out)
        self.assertTrue(out.splitlines()[-1].endswith("--create alice/app --visibility private --adopt app"), out)

    def test_epc_setup_plan_closes_with_show_the_user_this_plan_once_they_confirm_run_epc_setup_apply_the_command_spelling_every_answer_defaults_included(self):
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        out = self.setup("--plan", "--check", "proj=make test", cwd=folder)
        self.assertEqual(out.splitlines()[-1],
                         f"{PLAN_CLOSING}epc setup --apply --create alice/proj --visibility private --commit README.md "
                         "--adopt proj --check 'proj=make test'")
        self.assertIn("  proj: check make test\n", out)

    def test_epc_setup_and_epc_setup_plan_leave_every_file_and_ref_unchanged(self):
        self.host.repo("alice/app")
        empty = self.folder("empty")
        files = self.folder("files", **{"README.md": "# files\n", ".gitignore": "*.log\n"})
        clones = self.folder("clones", **{".env": "x\n"})
        self.checkout(clones / "app", origin=GITHUB_URL)
        mixed = self.folder("mixed", **{"notes.txt": "x\n"})
        self.checkout(mixed / "lib", "lib")
        app = self.checkout(self.outside / "app")
        git("worktree", "add", "-q", "-b", "feat/beside", self.outside / "app-feature", cwd=app)
        bare = self.dir / "outside" / "bare.git"
        run("git", "clone", "-q", "--bare", self.remote("core"), bare, cwd=self.dir)
        unnamed = self.checkout(self.outside / "unnamed", "web")
        git("remote", "remove", "origin", cwd=unnamed)
        before = snapshot(self.outside)
        for folder, answers in ((empty, ["--url", GITHUB_URL]), (files, []), (files, ["--url", GITHUB_URL]),
                                (clones, []), (mixed, []), (app, []), (bare, []), (unnamed, [])):
            for mode in ([], ["--plan", *answers]):
                with self.subTest(folder=folder.name, mode=mode):
                    self.setup(*mode, cwd=folder)
                    self.assertEqual(snapshot(self.outside), before)
        self.assertFalse((self.dir / "cache").exists())
        self.assertEqual(self.host.writes, [])

    def test_epc_setup_names_the_resume_step_of_the_agent_and_front_end_running_it(self):
        cases = {(("CLAUDECODE", "1"),): "exit, then `claude --continue` in /ws",
                 (("CLAUDECODE", "1"), ("CLAUDE_CODE_ENTRYPOINT", "claude-vscode")):
                     "reload the window, then reopen this conversation from the Claude Code panel's Session history",
                 (("CLAUDECODE", "1"), ("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")):
                     "reopen this conversation in the Code tab",
                 (("CLAUDECODE", "1"), ("CLAUDE_CODE_ENTRYPOINT", "sdk-py")): "exit, then `claude --continue` in /ws",
                 (("CODEX_THREAD_ID", "t"),): "exit, then `codex resume --last` in /ws",
                 (): "restart your agent session in /ws and continue this conversation"}
        for env, step in cases.items():
            with self.subTest(env=env):
                self.assertEqual(setup.resume_step(dict(env), "/ws"), step)

    def test_epc_setup_plan_in_a_folder_converted_in_place_closes_its_building_with_the_resume_step(self):
        app = self.checkout(self.outside / "app")
        env = {key: value for key, value in self.env.items() if not key.startswith(("CLAUDE", "CODEX"))}
        result = self.run_setup("--plan", cwd=app, env=dict(env, CODEX_SESSION_ID="s"))
        self.assertIn(f"  restart the session in the workspace: exit, then `codex resume --last` in {app}; then say: "
                      f"continue setup. A fresh session at {app} runs instead: epc setup --apply --adopt none\n",
                      result.stdout)


class FrontEndTest(unittest.TestCase):
    def test_front_end_names_claude_codes_cli_from_claudecode_with_claude_code_entrypoint_cli_or_unset(self):
        self.assertEqual(setup.front_end({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}), ("claude", "cli"))
        self.assertEqual(setup.front_end({"CLAUDECODE": "1"}), ("claude", "cli"))

    def test_front_end_names_claude_code_in_vs_code_from_claude_code_entrypoint_claude_vscode(self):
        self.assertEqual(setup.front_end({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-vscode"}),
                         ("claude", "vscode"))

    def test_front_end_names_the_claude_desktop_app_from_claude_code_entrypoint_claude_desktop(self):
        self.assertEqual(setup.front_end({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}),
                         ("claude", "desktop"))

    def test_front_end_gives_another_claude_code_entrypoint_the_clis_line(self):
        env = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "sdk-py"}
        self.assertEqual(setup.front_end(env), ("claude", "cli"))
        self.assertEqual(setup.resume_step(env, "/ws"), setup.resume_step({"CLAUDECODE": "1"}, "/ws"))

    def test_front_end_names_codex_from_codex_session_id_or_codex_thread_id(self):
        self.assertEqual(setup.front_end({"CODEX_SESSION_ID": "s"}), ("codex", None))
        self.assertEqual(setup.front_end({"CODEX_THREAD_ID": "t"}), ("codex", None))

    def test_front_end_names_an_unknown_agent_where_no_marker_is_set(self):
        self.assertEqual(setup.front_end({}), (None, None))
        self.assertEqual(setup.front_end({"CLAUDECODE": "0"}), (None, None))


class ApplyTest(FolderTest):
    """epc setup --apply outside a workspace, served the fixture kit's releases, under no agent;
    gh repo create pushes to a bare repo under github/; git reaches local repos alone."""

    def setUp(self):
        super().setUp()
        env = {key: value for key, value in self.env.items() if not key.startswith(("CLAUDE", "CODEX"))}
        self.env = dict(env, EPICYCLE_REMOTE=str(test_epicycle.REMOTE),
                        EPICYCLE_ARCHIVE=f"file://{test_epicycle.ARCHIVES}/{{commit}}.tar.gz",
                        GIT_ALLOW_PROTOCOL="file")
        self.host.remotes = self.dir / "github"
        self.cli = dict(self.env, CLAUDECODE="1")

    def apply(self, *args, cwd, env=None):
        result = self.run_setup("--apply", *args, cwd=cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def last(self, out):
        return out.splitlines()[-1]

    def ran(self, out):
        """The steps --apply ran."""
        return [line for line in out.splitlines() if line.startswith("run: ")]

    def assertWorkspace(self, root, *repos):
        listed = json.loads((root / "epicycle.json").read_text())["repos"]
        self.assertEqual(sorted(listed), sorted(repos))
        for name in repos:
            self.assertTrue((root / "main" / name / ".git").is_dir(), name)

    def test_epc_setup_apply_in_claude_codes_cli_clones_into_a_folder_with_no_entry_and_closes_with_claude_continue_in_the_folder_and_say_continue_setup(self):
        folder = self.folder("empty")
        url = str(self.remote())
        out = self.apply("--url", url, "--adopt", "none", cwd=folder, env=self.cli)
        self.assertIn(f"run: epc clone {url} --dir .\n", out)
        self.assertWorkspace(folder, "app")
        self.assertEqual(self.last(out), f"Restart the session in the workspace: exit, then `claude --continue` in "
                                         f"{folder}; then say: continue setup. A fresh session at {folder} runs "
                                         f"instead: epc setup --apply --url {url} --adopt none")

    def test_epc_setup_apply_in_a_folder_of_dotfiles_alone_clones_into_the_repos_name_and_closes_with_the_fresh_session_line_alone_naming_that_folder_and_the_full_epc_setup_apply_command(self):
        folder = self.folder("dots", **{".env": "x\n"})
        url = str(self.remote())
        out = self.apply("--url", url, "--adopt", "none", cwd=folder, env=self.cli)
        self.assertWorkspace(folder / "app", "app")
        self.assertEqual(self.last(out), f"Open a new agent session at {folder / 'app'} and run: epc setup --apply "
                                         f"--url {url} --adopt none")
        self.assertNotIn("Restart", out)
        self.assertNotIn("claude --continue", out)

    def test_epc_setup_apply_rerun_after_the_clone_into_the_repos_name_skips_the_clone_and_names_the_fresh_session(self):
        folder = self.folder("dots", **{".env": "x\n"})
        url = str(self.remote())
        first = self.apply("--url", url, "--adopt", "none", cwd=folder)
        before = snapshot(folder)
        out = self.apply("--url", url, "--adopt", "none", cwd=folder)
        self.assertEqual(self.ran(out), [])
        self.assertEqual(self.last(out), self.last(first))
        self.assertEqual(snapshot(folder), before)

    def resumed(self, env):
        """The closing line of --apply converting a lone clone in place under env, and its folder."""
        app = self.checkout(self.outside / "app")
        return self.last(self.apply("--adopt", "none", cwd=app, env=env)), app

    def test_epc_setup_apply_in_vs_code_closes_with_reloading_the_window_and_session_history(self):
        line, _ = self.resumed(dict(self.cli, CLAUDE_CODE_ENTRYPOINT="claude-vscode"))
        self.assertIn("reload the window, then reopen this conversation from the Claude Code panel's Session history",
                      line)

    def test_epc_setup_apply_in_codex_closes_with_codex_resume_last_in_the_workspace(self):
        line, app = self.resumed(dict(self.env, CODEX_THREAD_ID="t"))
        self.assertIn(f"exit, then `codex resume --last` in {app}; then say: continue setup.", line)

    def test_epc_setup_apply_under_an_unknown_agent_closes_with_restarting_the_agent_session_in_the_workspace_and_continuing_this_conversation(self):
        line, app = self.resumed(self.env)
        self.assertIn(f"restart your agent session in {app} and continue this conversation", line)

    def test_each_resume_line_of_epc_setup_apply_also_prints_the_full_epc_setup_apply_command(self):
        self.host.repo("alice/app")
        envs = {"cli": self.cli, "vscode": dict(self.cli, CLAUDE_CODE_ENTRYPOINT="claude-vscode"),
                "desktop": dict(self.cli, CLAUDE_CODE_ENTRYPOINT="claude-desktop"),
                "codex": dict(self.env, CODEX_SESSION_ID="s"), "unknown": self.env}
        for name, env in envs.items():
            with self.subTest(front_end=name):
                app = self.checkout(self.outside / name, origin=GITHUB_URL)
                line = self.last(self.apply("--adopt", "app", "--check", "app=make test", cwd=app, env=env))
                self.assertTrue(line.startswith("Restart the session in the workspace: "), line)
                self.assertTrue(line.endswith(f"; then say: continue setup. A fresh session at {app} runs instead: "
                                              "epc setup --apply --adopt app --check 'app=make test'"), line)

    def test_epc_setup_apply_in_a_folder_of_files_commits_the_commit_paths_makes_the_repo_with_gh_repo_create_in_the_visibility_given_and_converts_it_in_place(self):
        folder = self.folder("proj", **{"README.md": "# proj\n", "notes.txt": "x\n", ".env": "x\n"})
        out = self.apply("--create", "alice/proj", "--visibility", "public", "--commit", "README.md", "--adopt", "none",
                         cwd=folder)
        primary = folder / "main" / "proj"
        self.assertWorkspace(folder, "proj")
        self.assertEqual(git("log", "--format=%s", cwd=primary), "chore: start the repo")
        self.assertEqual(git("ls-tree", "--name-only", "HEAD", cwd=primary), "README.md")
        self.assertIn(("/stub/gh", ["repo", "create", "alice/proj", "--source", ".", "--push", "--public"]),
                      self.host.writes)
        self.assertEqual(self.host.answers["/repos/alice/proj"]["visibility"], "public")
        bare = self.dir / "github" / "alice" / "proj.git"
        self.assertEqual(git("rev-parse", "HEAD", cwd=bare), git("rev-parse", "HEAD", cwd=primary))
        self.assertIn("run: epc convert --worktrees\n", out)
        self.assertTrue(self.last(out).startswith(f"Restart the session in the workspace: restart your agent session "
                                                  f"in {folder}"), out)

    def test_epc_setup_apply_converts_a_folder_of_checkouts_and_dotfiles_alone_in_place_the_folder_staying_the_workspace_root(self):
        folder = self.folder("project", **{".env": "x\n"})
        self.checkout(folder / "app")
        self.checkout(folder / "lib", "lib")
        out = self.apply("--adopt", "none", cwd=folder)
        self.assertWorkspace(folder, "app", "lib")
        self.assertTrue((folder / ".env").is_file())
        self.assertIn(f"A fresh session at {folder} runs instead: epc setup --apply --adopt none", self.last(out))

    def test_epc_setup_apply_converts_a_lone_clone_in_place_moving_its_linked_worktrees_into_the_layout(self):
        app = self.checkout(self.outside / "app")
        beside = self.outside / "app-feature"
        git("worktree", "add", "-q", "-b", "feat/beside", beside, cwd=app)
        self.apply("--adopt", "none", cwd=app)
        self.assertWorkspace(app, "app")
        self.assertFalse(beside.exists())
        self.assertEqual(git("branch", "--show-current", cwd=app / "feat-beside" / "app"), "feat/beside")

    def test_epc_setup_apply_converts_a_bare_repo_in_place_into_a_primary_checkout(self):
        bare = self.outside / "core.git"
        run("git", "clone", "-q", "--bare", self.remote("core"), bare, cwd=self.dir)
        out = self.apply("--adopt", "none", cwd=bare)
        self.assertWorkspace(bare, "core")
        self.assertEqual(self.last(out), f"Restart the session in the workspace: restart your agent session in {bare} "
                                         f"and continue this conversation; then say: continue setup. A fresh session "
                                         f"at {bare} runs instead: epc setup --apply --adopt none")
        primary = bare / "main" / "core"
        self.assertEqual(git("rev-parse", "--is-bare-repository", cwd=primary), "false")
        self.assertTrue((primary / "README.md").is_file())

    def test_epc_setup_apply_runs_no_building_step_whose_flag_the_command_leaves_out_and_without_adopt_or_an_open_adoption_issue_prints_the_plan_and_stops(self):
        files = self.folder("files", **{"README.md": "# files\n"})
        app = self.checkout(self.outside / "app")
        unnamed = self.checkout(self.outside / "unnamed", "web")
        git("remote", "remove", "origin", cwd=unnamed)
        before = snapshot(self.outside)
        for folder, args in ((files, ["--adopt", "none"]), (files, ["--create", "alice/files", "--adopt", "none"]),
                             (files, ["--commit", "README.md", "--adopt", "none"]), (unnamed, ["--adopt", "none"]),
                             (app, [])):
            with self.subTest(folder=folder.name, args=args):
                out = self.apply(*args, cwd=folder)
                self.assertIn("the plan:\n", out)
                self.assertTrue(self.last(out).startswith(PLAN_CLOSING), out)
                self.assertEqual(self.ran(out), [])
                self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(self.host.writes, [])

    def mixed_since_planned(self):
        """A folder of checkouts planned to convert in place, now holding other files too."""
        folder = self.folder("project", **{".env": "x\n"})
        self.checkout(folder / "app")
        self.checkout(folder / "lib", "lib")
        self.assertIn("  convert in place: epc convert --worktrees\n", self.setup("--plan", cwd=folder))
        (folder / "notes.txt").write_text("x\n")
        return folder

    def test_epc_setup_apply_where_a_folder_planned_to_convert_in_place_now_holds_other_files_prints_the_dir_question_and_points_to_epc_setup_plan(self):
        folder = self.mixed_since_planned()
        out = self.apply("--adopt", "none", cwd=folder)
        self.assertIn("Questions:\n  1. The workspace's folder, which the checkouts move into. Default: workspace. "
                      "Flag: --dir <dir>\n", out)
        self.assertEqual(self.last(out), "Ask the user the question, then run epc setup --plan --adopt none --dir <dir> "
                                         "and show the user its plan.")
        self.assertNotIn("the plan changed", out)

    def test_epc_setup_apply_prints_the_new_plan_and_changes_nothing_where_the_folder_the_plan_converts_in_place_now_holds_other_files(self):
        folder = self.mixed_since_planned()
        before = snapshot(self.outside)
        out = self.apply("--adopt", "none", cwd=folder)
        self.assertIn(f"found: {folder}, a folder of checkouts and other files\n  other entries: notes.txt\n", out)
        self.assertIn("  convert: epc convert --worktrees app lib --dir workspace\n", out)
        self.assertEqual(self.ran(out), [])
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_setup_apply_converts_a_folder_of_checkouts_and_other_files_into_dir_and_closes_with_the_fresh_session_line_alone_naming_dir_and_the_full_epc_setup_apply_command(self):
        folder = self.folder("project", **{"notes.txt": "x\n"})
        self.checkout(folder / "app")
        out = self.apply("--dir", "ws", "--adopt", "none", cwd=folder, env=self.cli)
        self.assertWorkspace(folder / "ws", "app")
        self.assertTrue((folder / "notes.txt").is_file())
        self.assertEqual(self.last(out), f"Open a new agent session at {folder / 'ws'} and run: epc setup --apply "
                                         "--dir ws --adopt none")
        self.assertNotIn("claude --continue", out)

    def test_epc_setup_apply_converts_nothing_where_a_refusal_stands_and_prints_each_with_its_fix(self):
        app = self.checkout(self.outside / "app")
        locked = self.outside / "app-locked"
        git("worktree", "add", "-q", "--lock", "-b", "feat/locked", locked, cwd=app)
        before = snapshot(self.outside)
        out = self.apply("--adopt", "none", cwd=app)
        self.assertIn(f"refused: the worktree {locked} is locked (added with --lock); unlock it: git -C {app} worktree "
                      f"unlock {locked}; then convert (the agent's fix)\n", out)
        self.assertEqual(self.last(out), "Fix each refusal, then run epc setup --apply --adopt none")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_setup_apply_rerun_after_the_conversion_skips_the_building_step_and_continues_in_the_workspace(self):
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        args = ["--create", "alice/proj", "--visibility", "private", "--commit", "README.md", "--adopt", "none"]
        self.apply(*args, cwd=folder)
        before = snapshot(folder)
        out = self.apply(*args, cwd=folder)
        self.assertEqual(out.splitlines()[0], f"found: {folder}, a workspace")
        self.assertEqual(self.ran(out), [])
        self.assertIn(f"\n{READY}\n", out)
        self.assertNotIn(PLAN_CLOSING, out)
        self.assertEqual(snapshot(folder), before)
        self.assertEqual(sum(path == "/stub/gh" for path, _ in self.host.writes), 1)

    def test_epc_setup_apply_rerun_after_the_new_repo_takes_up_from_the_conversion(self):
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        run("git", "init", "-q", folder, cwd=self.dir)
        git("add", "README.md", cwd=folder)
        git("commit", "-qm", "chore: start the repo", cwd=folder)
        git("remote", "add", "origin", "https://github.com/alice/proj.git", cwd=folder)
        out = self.apply("--create", "alice/proj", "--visibility", "private", "--commit", "README.md", "--adopt", "none",
                         cwd=folder)
        self.assertEqual(self.ran(out), ["run: epc convert --worktrees"])
        self.assertWorkspace(folder, "proj")

    def test_epc_setup_apply_rerun_after_the_first_commit_failed_commits_makes_the_repo_and_converts(self):
        folder = self.folder("proj", **{"README.md": "# proj\n"})
        hooks = self.dir / "failing-hooks"
        hooks.mkdir()
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "pre-commit").chmod(0o755)
        args = ["--create", "alice/proj", "--visibility", "private", "--commit", "README.md", "--adopt", "none"]
        failing = dict(self.env, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0=str(hooks))
        result = self.run_setup("--apply", *args, cwd=folder, env=failing)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(f"then run epc setup --apply {' '.join(args)}\n", result.stderr)
        self.assertIsNone(run("git", "rev-parse", "--verify", "-q", "HEAD", cwd=folder, check=False,
                              env=self.env).stdout.strip() or None)
        self.assertEqual(self.host.writes, [])
        out = self.apply(*args, cwd=folder)
        self.assertEqual(self.ran(out), ["run: git add -- README.md", "run: git commit -q -m 'chore: start the repo'",
                                         "run: gh repo create alice/proj --source . --push --private",
                                         "run: epc convert --worktrees"])
        self.assertWorkspace(folder, "proj")
        self.assertEqual(git("log", "--format=%s", cwd=folder / "main" / "proj"), "chore: start the repo")
        self.assertIn(f"runs instead: epc setup --apply {' '.join(args)}", self.last(out))

    def test_epc_setup_takes_an_unborn_checkout_without_origin_from_its_questions_through_its_plan_to_the_conversion(self):
        folder = self.folder("proj", **{"README.md": "# proj\n", ".env": "x\n"})
        run("git", "init", "-q", folder, cwd=self.dir)
        flags = [line.rpartition("Flag: ")[2] for line in self.questions(self.setup(cwd=folder))]
        self.assertEqual(flags[:3], ["--create <owner>/<name>", "--visibility public|private|internal",
                                     "--commit <path>,..."])
        self.assertIn("Default: README.md.", self.questions(self.setup(cwd=folder))[2])
        plan = self.setup("--plan", cwd=folder)
        self.assertIn("  commit README.md: git add -- README.md && git commit -m 'chore: start the repo'\n", plan)
        command = self.last(plan).removeprefix(PLAN_CLOSING)
        self.assertEqual(command, "epc setup --apply --create alice/proj --visibility private --commit README.md "
                                  "--adopt proj")
        out = self.apply(*shlex.split(command)[3:], cwd=folder)
        self.assertEqual(self.ran(out), ["run: git add -- README.md", "run: git commit -q -m 'chore: start the repo'",
                                         "run: gh repo create alice/proj --source . --push --private",
                                         "run: epc convert --worktrees"])
        self.assertWorkspace(folder, "proj")
        self.assertEqual(git("ls-tree", "--name-only", "HEAD", cwd=folder / "main" / "proj"), "README.md")

    def test_epc_setup_apply_refuses_the_new_repos_answers_in_a_lone_clone_whose_origin_predates_setup(self):
        app = self.checkout(self.outside / "app")
        before = snapshot(self.outside)
        result = self.run_setup("--apply", "--create", "alice/app", "--adopt", "none", cwd=app)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr, f"epc setup: {app} is a lone clone, which takes no --create; drop it, as epc "
                                        "setup's questions show\n")
        self.assertEqual(snapshot(self.outside), before)

    def test_epc_setup_apply_in_a_workspace_without_repos_adds_the_repo(self):
        ws = self.folder("ws")
        run(EPC, "init", cwd=ws, env=self.env)
        url = str(self.remote())
        out = self.apply("--url", url, "--adopt", "none", cwd=ws)
        self.assertIn(f"run: epc repo add {url}\n", out)
        self.assertWorkspace(ws, "app")
        self.assertIn(f"found: {ws}, a workspace\n", out)
        self.assertEqual(self.last(out), READY)


class WorkspaceTestCase(KitTest):
    """A workspace pinning v0.9.0: the fixture consumer, adopted, and the guests each test adds, each
    origin on GitHub (the stub) unless named otherwise."""

    def setUp(self):
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        tools = self.dir / "tools"
        tools.mkdir()
        self.host.cli(tools)
        self.env = dict(self.env, **self.host.env(), PATH=f"{tools}:{self.env['PATH']}")
        self.host.repo("alice/consumer")
        self.primary = self.consumer()
        self.ws = self.primary.parent.parent.resolve()
        self.origin("consumer", "https://github.com/alice/consumer.git")

    def config(self):
        return json.loads((self.ws / "epicycle.json").read_text())

    def write_config(self, data):
        (self.ws / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")

    def origin(self, name, url):
        data = self.config()
        data["repos"][name]["remotes"]["origin"] = url
        self.write_config(data)

    def guest(self, name, url=None, **repo):
        """A guest repo name: its primary checkout, listed in the workspace, its origin url (default:
        alice/name on GitHub, served by the stub with repo's fields); the harness rewritten."""
        url = url or f"https://github.com/alice/{name}.git"
        if "github.com" in url:
            self.host.repo(f"alice/{name}", **repo)
        source = self.dir / "sources" / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        commit(source, "chore: start")
        run("git", "clone", "-q", source, self.ws / "main" / name, cwd=self.dir)
        git("remote", "set-url", "origin", url, cwd=self.ws / "main" / name)
        data = self.config()
        data["repos"][name] = {"remotes": {"origin": url}}
        self.write_config(data)
        self.harness(self.primary)
        return self.ws / "main" / name

    def run_setup(self, *args, cwd=None, env=None):
        return run(EPC, "setup", *args, cwd=cwd or self.ws, env=env or self.env, check=False)

    def setup(self, *args, cwd=None, env=None):
        result = self.run_setup(*args, cwd=cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def questions(self, out):
        return [line.strip() for line in out.splitlines() if line[:3].strip().rstrip(".").isdigit()]

    def adoption(self, repo, number, repos, reviews=("[ ] Task review", "[ ] Final review")):
        """The open adoption issue repo#number adopting repos, its tasks <number>.<k> In progress and
        each of reviews naming them all."""
        names = ", ".join(repos)
        tasks = "\n".join(f"- [ ] {number}.{k} Adopt {name}: In progress" for k, name in enumerate(repos, 1))
        lines = "\n".join(f"- {review}: {names}" for review in reviews)
        self.host.issue(repo, number, "alice", title=setup.ISSUE_TITLE,
                        body=f"- Repos: {names}\n\n## Needs attention\n\n## Tasks\n\n{tasks}\n\n## Reviews\n\n{lines}\n")

    def feature_pull(self, repo, number, **fields):
        """The adoption feature's PR repo#number into main, its head the local feature branch, made at
        the primary checkout's HEAD where it is missing."""
        primary = self.ws / "main" / repo.partition("/")[2]
        if not git("branch", "--list", setup.FEATURE, cwd=primary):
            git("branch", setup.FEATURE, cwd=primary)
        sha = git("rev-parse", f"refs/heads/{setup.FEATURE}", cwd=primary)
        self.host.pull(repo, number, "alice", head=setup.FEATURE, title="adopt", sha=sha, **fields)

    def task_branch(self, repo, task, installed=True):
        """The task worktree of the adoption's task in repo's primary checkout; installed, holding the
        install's commit."""
        path = self.ws / ".tasks" / "chore-epicycle" / task / repo
        git("worktree", "add", "-q", "-b", f"task/chore/epicycle/{task}", path, cwd=self.ws / "main" / repo)
        if installed:
            (path / "epicycle.json").write_text(json.dumps({"version": "v0.9.0"}) + "\n")
            commit(path, "chore: adopt the epicycle workflow")
        return path

    def logged_out(self):
        return {key: value for key, value in self.env.items() if key != "GH_TOKEN"}

    def without_gh(self):
        """The environment with no gh on PATH and no token."""
        tools = self.dir / "no-gh"
        if not tools.exists():
            tools.mkdir()
            for name in ("git", "python3"):
                (tools / name).symlink_to(shutil.which(name, path=ENV["PATH"]))
        env = {key: value for key, value in self.env.items() if key != "GH_TOKEN"}
        return dict(env, PATH=f"{test_epicycle.KIT_BIN}:{tools}")


class WorkspaceSetupTest(WorkspaceTestCase):
    def test_epc_setup_in_a_task_worktree_examines_the_whole_workspace_and_names_its_folder(self):
        lib = self.guest("lib")
        task = self.ws / ".tasks" / "feat-docs" / "1" / "lib"
        git("worktree", "add", "-q", "-b", "task/feat/docs/1", task, cwd=lib)
        out = self.setup(cwd=task).splitlines()
        self.assertEqual(out[0], f"found: {self.ws}, a workspace")
        self.assertIn("  consumer (https://github.com/alice/consumer.git): adopted: main/consumer holds epicycle.json",
                      out)
        self.assertIn("  lib (https://github.com/alice/lib.git): adoptable", out)

    def test_epc_setup_at_a_pending_stop_read_from_the_adoption_issues_reviews_restates_the_review_and_names_reviewed_with_the_stop(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        self.task_branch("lib", "5.1")
        out = self.setup().splitlines()
        self.assertIn("pending: the task review of lib, its line under Reviews of https://github.com/alice/lib/issues/5",
                      out)
        self.assertIn(f"  run a worker-tier reviewer on each repo's task branch: lib task/chore/epicycle/5.1 in "
                      f"{self.ws / '.tasks' / 'chore-epicycle' / '5.1' / 'lib'}", out)
        self.assertEqual(out[-1], "Next, once the task review's findings are settled, run epc setup --apply "
                                  "--reviewed task")
        self.assertNotIn("Questions:", out)
        self.adoption("alice/lib", 5, ["lib"], reviews=("[x] Task review", "[ ] Final review"))
        self.feature_pull("alice/lib", 6, draft=True)
        out = self.setup().splitlines()
        self.assertIn("  run deliver's Final review of the feature chore/epicycle across its PRs: "
                      "https://github.com/alice/lib/pull/6", out)
        self.assertEqual(out[-1], "Next, once the final review's findings are settled, run epc setup --apply "
                                  "--reviewed final")

    def test_epc_setup_at_a_task_branch_without_the_installs_commit_names_the_step_left_and_no_review(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        task = self.task_branch("lib", "5.1", installed=False)
        out = self.setup()
        self.assertIn("  lib (https://github.com/alice/lib.git): adoption under way: its task branch "
                      "task/chore/epicycle/5.1, before the install's commit\n", out)
        self.assertNotIn("pending:", out)
        self.assertIn(f"  lib: run epc install in its task worktree {task} and commit its files; no check; ",
                      self.setup("--plan"))

    def test_epc_setup_in_a_workspace_without_repos_asks_for_the_url(self):
        ws = self.dir.resolve() / "bare-ws"
        ws.mkdir()
        (ws / "epicycle.json").write_text(json.dumps({"repos": {}}) + "\n")
        out = self.setup(cwd=ws)
        self.assertIn(f"found: {ws}, a workspace without repos\n", out)
        questions = self.questions(out)
        self.assertEqual(questions[0], "1. The URL of the repo to add to this workspace. Default: none; required. "
                                       "Flag: --url <url>")
        self.host.repo("alice/app")
        out = self.setup("--plan", "--url", "https://github.com/alice/app.git", cwd=ws)
        self.assertIn(f"  add https://github.com/alice/app.git to the workspace at {ws / 'main' / 'app'}: epc repo add "
                      "https://github.com/alice/app.git\n", out)
        self.assertNotIn("--check", out)

    def test_epc_setup_opens_its_block_with_installing_gh_and_gh_auth_login_where_an_origin_is_on_github_and_names_neither_where_none_is(self):
        self.guest("lib")
        lines = self.setup(env=self.without_gh()).splitlines()
        start = lines.index("Questions:")
        self.assertEqual(lines[start + 1],
                         "  Before --apply, the user runs: install gh (https://cli.github.com), then log in: gh auth login")
        self.assertIn("before --apply, the user runs: install gh (https://cli.github.com), then log in: gh auth login",
                      self.setup("--plan", env=self.without_gh()))
        self.origin("consumer", "https://example.invalid/consumer.git")
        self.origin("lib", "https://example.invalid/lib.git")
        for mode in ([], ["--plan"]):
            with self.subTest(mode=mode):
                out = self.setup(*mode, env=self.without_gh())
                self.assertNotIn("gh auth login", out)
                self.assertNotIn("install gh", out)

    def test_epc_setup_with_gh_logged_out_asks_to_adopt_the_repos_it_reads_as_guests_once_gh_is_logged_in(self):
        self.guest("lib")
        self.guest("web")
        env = {key: value for key, value in self.env.items() if key != "GH_TOKEN"}
        out = self.setup(env=env)
        self.assertIn("  Before --apply, the user runs: log in to GitHub: gh auth login\n", out)
        self.assertIn("1. The repos to adopt the epicycle workflow in once gh is logged in; setup reads lib, web as "
                      "guests. Default: lib,web. Flag: --adopt <repo>,...|none", self.questions(out))

    def test_epc_setup_asks_one_question_for_the_repos_to_adopt_defaulting_to_every_adoptable_guest(self):
        for name in ("lib", "web"):
            self.guest(name)
        self.guest("fork", fork=True)
        asked = [line for line in self.questions(self.setup()) if "--adopt" in line]
        self.assertEqual(asked, ["1. The repos to adopt the epicycle workflow in. Default: lib,web. "
                                 "Flag: --adopt <repo>,...|none"])
        self.assertTrue(self.setup("--plan").splitlines()[-1].endswith("epc setup --apply --adopt lib,web"))

    def test_epc_setup_asks_each_adopted_repos_check_and_checkout_setup_defaulting_to_none(self):
        for name in ("lib", "web"):
            self.guest(name)
        flags = [line.rpartition(". Flag: ")[0].rpartition("Default: ")[2] + " " + line.rpartition("Flag: ")[2]
                 for line in self.questions(self.setup())]
        self.assertEqual(flags[1:], ["none --check lib=<command>", "none --checkout-setup lib=<command>",
                                     "none --check web=<command>", "none --checkout-setup web=<command>"])
        out = self.setup("--plan", "--adopt", "lib", "--check", "lib=make test", "--checkout-setup", "lib=make deps")
        self.assertIn("lib: add its task worktree, run epc install there and commit its files; checkout setup make "
                      "deps, then check make test, committed in epicycle.json; ", out)
        self.assertTrue(out.splitlines()[-1].endswith(
            "epc setup --apply --adopt lib --check 'lib=make test' --checkout-setup 'lib=make deps'"))

    def test_epc_setup_offers_no_adoption_for_a_fork_a_repo_without_write_access_or_a_repo_off_github(self):
        self.guest("fork", fork=True)
        self.guest("theirs", push=False)
        self.guest("off", url="https://example.invalid/off.git")
        reasons = {"fork": "a guest and a fork; no adoption offer",
                   "theirs": "a guest the user cannot write to; no adoption offer",
                   "off": "a guest off GitHub; no adoption offer"}
        out = self.setup()
        self.assertNotIn("--adopt", out)
        plan = self.setup("--plan")
        self.assertIn("  adopt no repo\n", plan)
        for name, reason in reasons.items():
            with self.subTest(name=name):
                self.assertIn(f": {reason}\n", out)
                self.assertIn(f"  skip {name}: {reason}\n", plan)
                result = self.run_setup("--plan", "--adopt", name)
                self.assertEqual(result.stderr, f"epc setup: --adopt {name}: {reason}; drop it\n")

    def test_epc_setup_plan_holds_epc_update_at_the_root_where_the_workspaces_pin_predates_setups_release(self):
        releases = launcher.Releases(self.env["EPICYCLE_REMOTE"], self.env["EPICYCLE_ARCHIVE"], self.dir / "cache")
        newer = launcher.cached_release("v0.10.0", releases)
        pinned = self.ws / ".epicycle" / "v0.9.0"
        for tree, update in ((newer, True), (pinned, False), (ROOT, False)):
            with self.subTest(tree=tree):
                result = run(tree / "bin" / "epc", "setup", "--plan", cwd=self.ws, env=self.env, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(f"  update the workspace's pin v0.9.0 to v0.10.0, at {self.ws}: epc update\n"
                                 in result.stdout, update, result.stdout)

    def test_epc_setup_plan_names_the_issue_and_the_prs_the_adoption_opens_and_the_doctor_fixes_apply_runs(self):
        self.guest("lib")
        (self.ws / ".epicycle" / "v0.8.0").mkdir()
        (self.ws / "AGENTS.md").write_text("# Workspace\n")
        out = self.setup("--plan")
        self.assertIn(f"  doctor's fix, at {self.ws}: epc sync\n", out)
        self.assertIn(f"  doctor's fix, at {self.ws}: epc install\n", out)
        self.assertIn("  adopt lib in the feature chore/epicycle, opening its issue `chore/epicycle`: adopt the epicycle "
                      "workflow in lib; each step runs for every repo before the next\n", out)
        self.assertIn("land the task: epc worktree squash, opening its draft PR into main; ", out)

    def test_epc_setup_plan_names_each_repos_remaining_adoption_steps_where_one_repos_pr_merged_and_anothers_is_pending(self):
        self.guest("lib")
        self.guest("web")
        self.adoption("alice/lib", 5, ["lib", "web"], reviews=("[x] Task review", "[x] Final review"))
        self.feature_pull("alice/lib", 6, merged=True)
        self.host.file("alice/lib", "epicycle.json", "{}")
        self.feature_pull("alice/web", 7, draft=True)
        out = self.setup("--plan")
        self.assertIn("  lib: its default branch holds epicycle.json; epc sync brings it to its primary checkout\n", out)
        self.assertIn("  web: wait on its checks: epc watch --pr alice/web#7; mark it ready: epc pr ready; the user merges it\n",
                      out)
        self.assertIn("its issue https://github.com/alice/lib/issues/5;", out)
        self.assertTrue(out.splitlines()[-1].endswith("epc setup --apply --adopt lib,web"), out)
        again = self.setup("--plan", "--adopt", "lib,web", "--check", "lib=make test").splitlines()
        self.assertEqual(again[:-1], out.splitlines()[:-1])
        self.assertTrue(again[-1].endswith("epc setup --apply --adopt lib,web --check 'lib=make test'"), again[-1])

    def test_epc_setup_plan_takes_a_merged_or_adopted_repo_in_adopt_with_no_step_left_once_the_issue_closed(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"], reviews=("[x] Task review", "[x] Final review"))
        self.feature_pull("alice/lib", 6, merged=True)
        self.host.file("alice/lib", "epicycle.json", "{}")
        self.host.edit("alice/lib", 5, state="closed")
        out = self.setup("--plan", "--adopt", "lib,consumer", "--check", "lib=make test")
        self.assertIn("  lib: its default branch holds epicycle.json; epc sync brings it to its primary checkout\n", out)
        self.assertIn("  consumer: adopted: main/consumer holds epicycle.json; no step remains\n", out)
        self.assertNotIn("opening its issue", out)
        self.assertTrue(out.splitlines()[-1].endswith("epc setup --apply --adopt lib,consumer --check 'lib=make test'"),
                        out)

    def test_epc_setup_names_a_pr_closed_unmerged_and_gh_pr_reopen_with_its_url_as_the_users_item(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"], reviews=("[x] Task review", "[x] Final review"))
        self.feature_pull("alice/lib", 6, state="closed")
        url = "https://github.com/alice/lib/pull/6"
        self.assertIn(f"  lib (https://github.com/alice/lib.git): its PR {url} closed unmerged; the user's item: gh pr "
                      f"reopen {url}, or on the user's word epc setup --apply --end lib\n", self.setup())
        self.assertIn(f"  lib: its PR {url} closed unmerged: the user's gh pr reopen {url}, or on the user's word "
                      "epc setup --apply --end lib\n", self.setup("--plan"))

    def test_epc_setup_counts_an_adoption_under_way_while_its_issue_is_open_and_the_workspace_ready_once_none_is(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        out = self.setup()
        self.assertIn("  the adoption: its issue https://github.com/alice/lib/issues/5 is open, adopting lib\n", out)
        self.assertNotIn("ready:", out)
        self.host.edit("alice/lib", 5, state="closed")
        out = self.setup()
        self.assertNotIn("the adoption:", out)
        self.assertIn("ready: epc doctor passes and no adoption is under way; nothing to do\n", out)

    def test_epc_setup_with_the_adoption_issue_unread_counts_no_workspace_ready(self):
        self.guest("lib")
        out = self.setup(env=self.logged_out())
        self.assertIn("  the adoption: its issue waits for gh auth login\n", out)
        self.assertNotIn("ready:", out)
        self.assertIn("  the adoption issue waits for gh auth login: setup reads it then, resuming an adoption under "
                      "way\n", self.setup("--plan", env=self.logged_out()))
        self.host.deny("/repos/alice/consumer/issues", 500, "down")
        out = self.setup()
        self.assertRegex(out, r"\n  the adoption: its issue is unread: 500 .*\n")
        self.assertNotIn("ready:", out)

    def test_epc_setup_relays_a_doctor_run_that_fails_as_one_problem_with_its_last_line(self):
        (self.ws / ".epicycle" / "v0.9.0" / "blocks" / "workspace.md").unlink()
        out = self.setup()
        self.assertRegex(out, r"\n  epc doctor: epc doctor exited 1: FileNotFoundError: .*workspace\.md'\n")
        self.assertNotIn("Traceback", out)
        self.assertNotIn("ready:", out)

    def test_epc_setup_drops_a_doctor_runs_stray_stderr_line_where_it_exits_zero(self):
        doctor = self.ws / ".epicycle" / "v0.9.0" / "bin" / "epc"
        doctor.write_text("#!/bin/sh\necho 'a stray warning' >&2\necho 'epc doctor: v0.9.0 ok'\n")
        out = self.setup()
        self.assertIn("  epc doctor: passes\n", out)
        self.assertNotIn("stray", out)
        self.assertNotIn("exited", out)

    def test_epc_setup_lists_each_other_doctor_line_as_the_agents_item_and_names_no_ready_workspace_nothing_to_do(self):
        data = json.loads((self.primary / "epicycle.json").read_text())
        del data["check"]
        (self.primary / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        line = "main/consumer: consumer holds no check; declare check.commit in its epicycle.json"
        self.assertIn(f"  the agent's item from epc doctor: {line}\n", self.setup("--plan"))
        out = self.setup()
        self.assertIn(f"  epc doctor: {line}\n", out)
        self.assertIn("ready: epc doctor passes and no adoption is under way; doctor's fixes and items wait, which "
                      "epc setup --plan lists\n", out)

    def test_epc_setup_in_a_workspace_whose_doctor_passes_prints_nothing_to_do_with_its_offers(self):
        self.guest("lib")
        self.host.settings("alice/consumer", reported=["test"], allow_squash_merge=True)
        lines = self.setup().splitlines()
        at = lines.index("ready: epc doctor passes and no adoption is under way; nothing to do")
        self.assertEqual(lines[at + 1:at + 5], [
            "offers, made on each run:",
            "  the user runs epc host setup to apply the kit's settings to main/consumer, whose settings differ",
            "  adopting the epicycle workflow, through the questions below",
            "Questions:"])

    def test_epc_setup_offers_a_declined_adoption_again_on_its_next_run(self):
        self.guest("lib")
        asked = "1. The repos to adopt the epicycle workflow in. Default: lib. Flag: --adopt <repo>,...|none"
        self.assertIn(asked, self.questions(self.setup()))
        self.assertIn("  adopt no repo\n", self.setup("--plan", "--adopt", "none"))
        self.assertIn(asked, self.questions(self.setup()))

    def test_epc_setup_and_epc_setup_plan_in_a_workspace_leave_every_file_and_ref_unchanged(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        before = snapshot(self.ws)
        for mode in ([], ["--plan"]):
            with self.subTest(mode=mode):
                self.setup(*mode)
                self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(self.host.writes, [])

    def test_epc_setup_with_a_repos_draft_pr_ready_pr_or_pr_closed_unmerged_asks_no_question_and_closes_with_the_next_steps_command(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"], reviews=("[x] Task review", "[x] Final review"))
        opened = ("Next, run epc watch --pr alice/lib#6; once the user answers an item or merges a PR, run epc setup "
                  "--apply")
        for fields, last in (({"draft": True}, opened), ({}, opened),
                             ({"state": "closed"}, "Next, once the user reopens the PR or asks to end its adoption, "
                                                   "run epc setup --apply")):
            with self.subTest(fields=fields):
                self.feature_pull("alice/lib", 6, **fields)
                out = self.setup()
                self.assertNotIn("Questions:", out)
                self.assertEqual(self.questions(out), [])
                self.assertEqual(out.splitlines()[-1], last)

    def test_epc_setup_with_an_open_adoption_offers_the_adopt_question_only_for_a_repo_outside_it(self):
        self.guest("lib")
        self.guest("web")
        self.adoption("alice/lib", 5, ["lib"], reviews=("[x] Task review", "[x] Final review"))
        self.feature_pull("alice/lib", 6, draft=True)
        out = self.setup()
        self.assertEqual(self.questions(out), [
            "1. The repos to adopt the epicycle workflow in: the adoption's lib, and those of web to join it. "
            "Default: lib. Flag: --adopt <repo>,...",
            "2. web's check, where adopted: a command run from its root on every commit; propose one from the repo's "
            "CI, scripts and docs. Default: none. Flag: --check web=<command>",
            "3. web's checkout setup, where adopted: a command run in each new checkout; propose one from the repo's "
            "docs. Default: none. Flag: --checkout-setup web=<command>"])
        self.assertEqual(out.splitlines()[-1], CLOSING)
        self.assertTrue(self.setup("--plan", "--adopt", "lib,web").splitlines()[-1].startswith(
            PLAN_CLOSING + "epc setup --apply --adopt lib,web"))
        self.adoption("alice/lib", 5, ["lib", "web"], reviews=("[x] Task review", "[x] Final review"))
        self.feature_pull("alice/web", 7, draft=True)
        out = self.setup()
        self.assertEqual(self.questions(out), [])
        self.assertTrue(out.splitlines()[-1].startswith("Next, run epc watch --pr alice/lib#6 alice/web#7; "), out)

    def test_epc_setup_apply_adopt_none_in_a_ready_workspace_with_no_adoption_prints_the_ready_output_and_in_a_workspace_with_doctors_items_closes_with_the_next_steps_command(self):
        self.guest("lib")
        out = self.setup("--apply", "--adopt", "none")
        self.assertIn(f"\n{READY}\n", out)
        self.assertNotIn(PLAN_CLOSING, out)
        self.assertNotIn("Next,", out)
        data = json.loads((self.primary / "epicycle.json").read_text())
        del data["check"]
        (self.primary / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        out = self.setup("--apply", "--adopt", "none")
        self.assertIn("  the agent: from epc doctor: main/consumer: consumer holds no check; declare check.commit in "
                      "its epicycle.json\n", out)
        self.assertEqual(out.splitlines()[-1],
                         "Next, act on the agent's items, then run epc setup --apply --adopt none")
        self.assertEqual(self.host.writes, [])

    def test_epc_setup_apply_adopt_naming_fewer_repos_than_the_open_adoption_refuses_naming_end(self):
        self.guest("lib")
        self.guest("web")
        self.adoption("alice/lib", 5, ["lib", "web"])
        before = snapshot(self.ws)
        for adopt in ("lib", "none"):
            with self.subTest(adopt=adopt):
                result = self.run_setup("--apply", "--adopt", adopt)
                self.assertEqual(result.returncode, 1)
                left = "web" if adopt == "lib" else "lib, web"
                self.assertEqual(result.stderr.splitlines()[-1], (
                    f"epc setup: --adopt leaves out {left} of the open adoption https://github.com/alice/lib/issues/5: "
                    f"name {'it' if adopt == 'lib' else 'them'}, or on the user's word end a repo's adoption: "
                    "epc setup --apply --end <repo>"))
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual(self.host.writes, [])

    def test_epc_setup_plan_at_the_task_stop_names_the_check_committed_on_the_task_branch(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        path = self.task_branch("lib", "5.1")
        (path / "epicycle.json").write_text(json.dumps({"version": "v0.9.0", "check": "make test",
                                                        "checkout": {"setup": "make deps"}}) + "\n")
        commit(path, "chore: set the repo's check")
        for args in ([], ["--check", "lib=other"], ["--checkout-setup", "lib=other"]):
            with self.subTest(args=args):
                out = self.setup("--plan", "--adopt", "lib", *args)
                self.assertIn("  lib: checkout setup make deps, then check make test, committed in epicycle.json; the "
                              "task review; ", out)

    def test_epc_setup_plan_at_the_task_stop_names_no_checkout_setup_answer_beside_a_check_committed_alone(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        path = self.task_branch("lib", "5.1")
        (path / "epicycle.json").write_text(json.dumps({"version": "v0.9.0", "check": "make test"}) + "\n")
        commit(path, "chore: set the repo's check")
        out = self.setup("--plan", "--adopt", "lib", "--checkout-setup", "lib=other")
        self.assertIn("  lib: check make test, committed in epicycle.json; the task review; ", out)
        self.assertNotIn("checkout setup other", out)

    def test_epc_setup_plan_at_the_task_stop_names_no_answer_where_the_task_branch_holds_the_agents_commit_without_a_check(self):
        lib = self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        git("branch", "chore/epicycle", cwd=lib)
        path = self.task_branch("lib", "5.1")
        (path / "epicycle.json").write_text(json.dumps({"version": "v0.9.0", "checkout": {"setup": "make deps"}})
                                            + "\n")
        commit(path, "chore: set the repo's checkout setup")
        out = self.setup("--plan", "--adopt", "lib", "--check", "lib=make test")
        self.assertIn("  lib: checkout setup make deps, then no check; its PR takes deliver's no-check item; the task "
                      "review; ", out)
        self.assertNotIn("make test,", out)

    def test_epc_setup_at_a_pending_review_stop_asks_no_question_for_a_guest_outside_the_adoption(self):
        self.guest("lib")
        self.guest("web")
        self.adoption("alice/lib", 5, ["lib"])
        self.task_branch("lib", "5.1")
        out = self.setup()
        self.assertIn("pending: the task review of lib, its line under Reviews of https://github.com/alice/lib/issues/5",
                      out)
        self.assertNotIn("Questions:", out)
        self.assertEqual(out.splitlines()[-1], "Next, once the task review's findings are settled, run epc setup "
                                               "--apply --reviewed task")
        self.adoption("alice/lib", 5, ["lib"], reviews=("[x] Task review", "[ ] Final review"))
        self.feature_pull("alice/lib", 6, draft=True)
        out = self.setup()
        self.assertIn("pending: the final review of lib, its line under Reviews of https://github.com/alice/lib/issues/5",
                      out)
        self.assertNotIn("Questions:", out)
        self.assertEqual(out.splitlines()[-1], "Next, once the final review's findings are settled, run epc setup "
                                               "--apply --reviewed final")

    def test_epc_setup_asks_the_check_of_an_adoption_repo_before_the_installs_commit_and_closes_with_apply(self):
        self.guest("lib")
        self.adoption("alice/lib", 5, ["lib"])
        self.task_branch("lib", "5.1", installed=False)
        out = self.setup()
        self.assertEqual(self.questions(out), [
            "1. lib's check, where adopted: a command run from its root on every commit; propose one from the repo's "
            "CI, scripts and docs. Default: none. Flag: --check lib=<command>",
            "2. lib's checkout setup, where adopted: a command run in each new checkout; propose one from the repo's "
            "docs. Default: none. Flag: --checkout-setup lib=<command>"])
        self.assertEqual(out.splitlines()[-1],
                         "Ask the user all of them in one message, then run epc setup --apply <flags>.")


class AdoptTestCase(WorkspaceTestCase):
    """epc setup --apply adopting guests: each origin on GitHub, its git URL reaching a bare repo under
    github/, served by the stub."""

    def setUp(self):
        super().setUp()
        self.github = self.dir / "github"
        self.env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{self.github}/.insteadOf",
                        GIT_CONFIG_VALUE_0="https://github.com/", GIT_ALLOW_PROTOCOL="file")
        bare = self.github / "alice" / "consumer.git"
        run("git", "clone", "-q", "--bare", self.primary, bare, cwd=self.dir)
        run("git", "remote", "add", "origin", "https://github.com/alice/consumer.git", cwd=self.primary, env=self.env)
        run("git", "fetch", "-q", "origin", cwd=self.primary, env=self.env)
        run("git", "remote", "set-head", "origin", "main", cwd=self.primary, env=self.env)
        run("git", "branch", "--set-upstream-to", "origin/main", cwd=self.primary, env=self.env)

    def adoptable(self, name, default="main"):
        """A guest name whose default branch is default, cloned from its bare repo under github/; a
        default besides main holds a main too."""
        source = self.dir / "sources" / name
        run("git", "init", "-q", "-b", "main", source, cwd=self.dir)
        (source / "README.md").write_text(f"# {name}\n")
        commit(source, "chore: start")
        if default != "main":
            git("switch", "-q", "-c", default, cwd=source)
            (source / f"{default}.txt").write_text(f"{default}\n")
            commit(source, f"chore: start {default}")
        bare = self.github / "alice" / f"{name}.git"
        run("git", "clone", "-q", "--bare", source, bare, cwd=self.dir)
        git("symbolic-ref", "HEAD", f"refs/heads/{default}", cwd=bare)
        url = f"https://github.com/alice/{name}.git"
        run("git", "clone", "-q", url, self.ws / "main" / name, cwd=self.dir, env=self.env)
        self.host.repo(f"alice/{name}", default=default)
        data = self.config()
        data["repos"][name] = {"remotes": {"origin": url}}
        self.write_config(data)
        self.harness(self.primary)
        return self.ws / "main" / name

    def apply(self, *args, cwd=None, env=None, ok=True):
        result = self.run_setup("--apply", *args, cwd=cwd, env=env)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def ran(self, result):
        return [line for line in result.stdout.splitlines() if line.startswith("run: ")]

    def task(self, name, task):
        return self.ws / ".tasks" / "chore-epicycle" / task / name

    def issue(self, repo="alice/lib", number=1):
        return self.host.issues[repo][number]

    def created(self, repo="alice/lib", number=1):
        """The body setup wrote first to the adoption issue."""
        return next(data["body"] for path, data in self.host.writes
                    if path == f"/repos/{repo}/issues/{number}" and "body" in data)

    def subject(self, ref, checkout):
        return git("log", "-1", "--format=%s", ref, cwd=checkout)

    def pulls(self, repo):
        return list(self.host.pulls.get(repo, {}).values())

    def close(self, name, number):
        """The user's close of name's PR number unmerged, its head the feature branch pushed to origin."""
        repo = f"alice/{name}"
        sha = git("rev-parse", f"refs/heads/{setup.FEATURE}", cwd=self.github / "alice" / f"{name}.git")
        self.host.pulls[repo][number]["head"]["sha"] = sha
        self.host.commit(repo, sha, "2026-01-01T00:00:00Z")
        self.host.edit(repo, number, state="closed")


class AdoptTest(AdoptTestCase):
    def test_epc_setup_apply_opens_the_chore_epicycle_feature_issue_in_the_first_adopting_repo_its_repos_in_workspace_order_one_planned_task_per_repo_its_reviews_unchecked_and_no_base_line(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "web,lib")
        self.assertEqual(self.issue()["title"], "`chore/epicycle`: adopt the epicycle workflow")
        self.assertEqual(self.created(), "- Repos: lib, web\n\n## Needs attention\n\n## Tasks\n\n"
                                         "- [ ] 1.1 Adopt lib: Planned\n- [ ] 1.2 Adopt web: Planned\n\n## Reviews\n\n"
                                         "- [ ] Task review: lib, web\n- [ ] Final review: lib, web\n")
        self.assertNotIn("Base:", self.issue()["body"])
        self.assertNotIn("alice/web", self.host.issues)

    def test_epc_setup_apply_sets_the_feature_issue_type_where_the_host_offers_it_and_opens_the_issue_without_one_where_it_offers_none(self):
        self.adoptable("lib")
        self.host.issue_types("alice/lib", "Bug", "Feature", enabled=False)
        self.apply("--adopt", "lib")
        self.assertIsNone(self.issue()["type"])
        posted = [data for path, data in self.host.writes if path == "/repos/alice/lib/issues"]
        self.assertNotIn("type", posted[0])
        self.host.edit("alice/lib", 1, state="closed")
        self.host.issue_types("alice/lib", "Bug", "Feature")
        self.apply("--adopt", "lib")
        self.assertNotIn("/orgs/alice/issue-types", self.host.requests)
        self.assertEqual(self.host.issues["alice/lib"][2]["type"], {"name": "Feature"})

    def test_epc_setup_apply_adopts_a_repo_on_main_and_a_repo_whose_default_branch_is_develop_and_which_holds_a_main_each_pr_into_its_own_default_branch(self):
        self.adoptable("lib")
        web = self.adoptable("web", default="develop")
        self.apply("--adopt", "lib,web")
        self.apply("--adopt", "lib,web", "--reviewed", "task")
        self.assertEqual([(pull["base"]["ref"], pull["draft"]) for pull in self.pulls("alice/lib")], [("main", True)])
        self.assertEqual([(pull["base"]["ref"], pull["draft"]) for pull in self.pulls("alice/web")],
                         [("develop", True)])
        self.assertTrue((self.ws / "chore-epicycle" / "web" / "develop.txt").is_file())
        self.assertEqual(git("config", "branch.chore/epicycle.epicycleBase", cwd=web), "develop")

    def test_epc_setup_apply_rerun_names_the_missing_repos_alone_in_the_feature_worktree_add_and_each_pr_still_targets_its_own_default_branch(self):
        self.adoptable("lib")
        self.adoptable("web", default="develop")
        self.assertIn("run: epc worktree add chore/epicycle --repo lib", self.ran(self.apply("--adopt", "lib")))
        ran = self.ran(self.apply("--adopt", "lib,web", "--reviewed", "task"))
        self.assertIn("run: epc worktree add chore/epicycle --repo web", ran)
        self.assertEqual([line for line in ran if "worktree add chore" in line],
                         ["run: epc worktree add chore/epicycle --repo web"])
        self.apply("--adopt", "lib,web", "--reviewed", "task")
        self.assertEqual([pull["base"]["ref"] for pull in self.pulls("alice/lib")], ["main"])
        self.assertEqual([pull["base"]["ref"] for pull in self.pulls("alice/web")], ["develop"])

    def test_epc_setup_apply_rerun_reuses_the_open_adoption_issue_and_resumes_from_its_branches(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        head = git("rev-parse", "task/chore/epicycle/1.1", cwd=self.ws / "main" / "lib")
        result = self.apply("--adopt", "lib")
        self.assertEqual(self.ran(result), [])
        self.assertEqual(list(self.host.issues["alice/lib"]), [1])
        self.assertEqual(git("rev-parse", "task/chore/epicycle/1.1", cwd=self.ws / "main" / "lib"), head)
        self.assertIn("pending: the task review of lib", result.stdout)

    def test_epc_setup_apply_without_adopt_takes_the_open_adoption_issues_repos_line_as_the_adopt_set(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib")
        result = self.apply()
        self.assertEqual(result.stdout.splitlines()[-1],
                         "Next, once the task review's findings are settled, run epc setup --apply --adopt lib "
                         "--reviewed task")
        self.apply("--reviewed", "task")
        self.assertEqual(len(self.pulls("alice/lib")), 1)
        self.assertEqual(self.pulls("alice/web"), [])

    def test_epc_setup_apply_without_adopt_and_without_an_open_adoption_issue_prints_the_plan_and_stops(self):
        self.adoptable("lib")
        before = snapshot(self.ws)
        result = self.apply()
        self.assertEqual(self.ran(result), [])
        self.assertTrue(result.stdout.splitlines()[-1].startswith(PLAN_CLOSING + "epc setup --apply --adopt lib"))
        self.assertEqual(self.host.writes, [])
        self.assertEqual(snapshot(self.ws), before)

    def test_epc_setup_apply_prints_the_new_plan_and_stops_where_a_repo_the_adopt_set_names_is_now_unadoptable(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.adoption("alice/lib", 5, ["lib", "web"])
        self.host.answers["/repos/alice/web"]["fork"] = True
        before = snapshot(self.ws)
        for args in ([], ["--adopt", "lib,web", "--check", "web=true"]):
            with self.subTest(args=args):
                result = self.apply(*args)
                lines = result.stdout.splitlines()
                self.assertEqual(lines[0], "the plan changed: web is now a guest and a fork; no adoption offer")
                self.assertEqual(lines[-1], PLAN_CLOSING + "epc setup --apply --adopt lib")
                self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)

    def test_epc_setup_apply_counts_a_repo_whose_default_branch_now_holds_epicycle_json_as_progress(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.adoption("alice/lib", 5, ["lib", "web"])
        self.host.file("alice/web", "epicycle.json", "{}")
        result = self.apply()
        self.assertNotIn("the plan changed", result.stdout)
        self.assertIn("run: epc worktree add chore/epicycle --repo lib", self.ran(result))
        self.assertFalse(self.task("web", "5.2").exists())
        self.assertIn("pending: the task review of lib, its line", result.stdout)

    def test_epc_setup_apply_installs_in_every_repos_task_worktree_before_any_repos_check_runs(self):
        self.adoptable("lib")
        self.adoptable("web")
        ran = self.ran(self.apply("--adopt", "lib,web", "--check", "lib=true", "--check", "web=true"))
        steps = [line.split("  (in ")[0] for line in ran if line in ("run: epc install",) or "  (in " in line]
        self.assertEqual(steps, ["run: epc install", "run: epc install", "run: true", "run: true"])

    def test_epc_setup_apply_commits_the_installs_files_on_each_task_branch(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib,web")
        for name, task in (("lib", "1.1"), ("web", "1.2")):
            with self.subTest(name=name):
                primary = self.ws / "main" / name
                branch = f"task/chore/epicycle/{task}"
                self.assertEqual(self.subject(branch, primary), "chore: adopt the epicycle workflow")
                files = git("show", "--name-only", "--format=", branch, cwd=primary).splitlines()
                self.assertIn("epicycle.json", files)
                self.assertIn("CLAUDE.md", files)
                self.assertEqual(git("status", "--porcelain", cwd=self.task(name, task)), "")

    def test_epc_setup_apply_runs_the_checkout_setup_then_the_check_in_the_task_worktree_then_commits_them_in_epicycle_json(self):
        self.adoptable("lib")
        log = self.dir / "steps.log"
        setup_command, check = f"echo setup $(pwd -P) >>{log}", f"echo check $(pwd -P) >>{log}"
        self.apply("--adopt", "lib", "--check", f"lib={check}", "--checkout-setup", f"lib={setup_command}")
        task = self.task("lib", "1.1")
        self.assertEqual(log.read_text().splitlines()[:2], [f"setup {task}", f"check {task}"])
        primary = self.ws / "main" / "lib"
        self.assertEqual(self.subject("task/chore/epicycle/1.1", primary), "chore: set the repo's check")
        data = json.loads(git("show", "task/chore/epicycle/1.1:epicycle.json", cwd=primary))
        self.assertEqual((data["check"], data["checkout"]["setup"]), (check, setup_command))
        self.assertEqual(git("status", "--porcelain", cwd=task), "")

    def failed_check(self):
        """lib adopted with the check false, stopped at it."""
        self.adoptable("lib")
        return self.apply("--adopt", "lib", "--check", "lib=false", ok=False)

    def test_epc_setup_apply_stops_at_a_failing_check_naming_the_task_worktree_and_the_primary_checkout_commits_nothing_of_it_and_leaves_the_task_worktree_clean(self):
        result = self.failed_check()
        task, primary = self.task("lib", "1.1"), self.ws / "main" / "lib"
        self.assertEqual(result.stderr.splitlines()[-1] + "\n", f"epc setup: lib's check `false` failed in its task worktree {task}: fix the "
                                        "repo's files or epicycle.json there, commit, then run epc setup --apply "
                                        "--adopt lib --check lib=false; where it fails on main in its primary "
                                        f"checkout {primary} too, drop the check: epc setup --apply --adopt lib\n")
        self.assertEqual(self.subject("task/chore/epicycle/1.1", primary), "chore: adopt the epicycle workflow")
        self.assertEqual(git("status", "--porcelain", cwd=task), "")
        self.assertNotIn("check", json.loads((task / "epicycle.json").read_text()))

    def test_epc_setup_apply_names_the_failing_answer_alone_to_drop_a_failing_checkout_setup_or_a_failing_check(self):
        self.adoptable("lib")
        for setup_command, check, dropped in (("false", "true", "--check lib=true"),
                                              ("true", "false", "--checkout-setup lib=true")):
            with self.subTest(check=check):
                result = self.apply("--adopt", "lib", "--check", f"lib={check}", "--checkout-setup",
                                    f"lib={setup_command}", ok=False)
                kind = "checkout setup" if setup_command == "false" else "check"
                self.assertTrue(result.stderr.endswith(f"drop the {kind}: epc setup --apply --adopt lib {dropped}\n"),
                                result.stderr)

    def test_epc_setup_apply_rerun_counts_the_check_step_done_where_the_agent_committed_to_epicycle_json_after_a_failed_check_keeping_it_over_the_check_answer(self):
        self.failed_check()
        task = self.task("lib", "1.1")
        data = json.loads((task / "epicycle.json").read_text())
        data["checkout"] = {"teardown": "true"}
        (task / "epicycle.json").write_text(json.dumps(data, indent=2) + "\n")
        commit(task, "chore: tear down each checkout")
        kept = (task / "epicycle.json").read_text()
        result = self.apply("--adopt", "lib", "--check", "lib=false")
        self.assertNotIn("run: false", result.stdout)
        self.assertIn("pending: the task review of lib", result.stdout)
        self.assertEqual((task / "epicycle.json").read_text(), kept)
        self.assertNotIn("check", json.loads(kept))

    def test_epc_setup_apply_rerun_without_a_repos_check_adopts_it_with_the_committed_epicycle_json_and_raises_deliver_s_no_check_item_on_its_pr(self):
        self.failed_check()
        self.apply("--adopt", "lib")
        self.apply("--adopt", "lib", "--reviewed", "task")
        pull = self.pulls("alice/lib")[0]
        self.assertIn(f"- [ ] {setup.no_check_item('lib')}", pull["body"])
        primary = self.ws / "main" / "lib"
        self.assertNotIn("check", json.loads(git("show", "chore/epicycle:epicycle.json", cwd=primary)))
        result = self.apply("--adopt", "lib")
        self.assertNotIn("run: epc pr needs", result.stdout)

    def test_epc_setup_apply_stops_once_for_the_task_review_of_every_repos_task_branch_and_without_reviewed_task_stays_at_the_stop_and_lands_nothing(self):
        self.adoptable("lib")
        self.adoptable("web")
        for run_number in (1, 2):
            with self.subTest(run=run_number):
                lines = self.apply("--adopt", "lib,web").stdout.splitlines()
                self.assertEqual([line for line in lines if line.startswith("pending:")],
                                 ["pending: the task review of lib, web, its line under Reviews of "
                                  "https://github.com/alice/lib/issues/1"])
                self.assertIn(f"  run a worker-tier reviewer on each repo's task branch: lib task/chore/epicycle/1.1 in "
                              f"{self.task('lib', '1.1')}, web task/chore/epicycle/1.2 in {self.task('web', '1.2')}",
                              lines)
                self.assertEqual(lines[-1],
                                 "Next, once the task review's findings are settled, run epc setup --apply --adopt "
                                 "lib,web --reviewed task")
                self.assertEqual(self.pulls("alice/lib") + self.pulls("alice/web"), [])
                self.assertFalse(any("squash" in line for line in lines))

    def test_epc_setup_apply_reviewed_task_checks_the_task_review_line_naming_the_repos_lands_each_task_and_opens_the_draft_prs(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib,web")
        result = self.apply("--adopt", "lib,web", "--reviewed", "task")
        text = self.issue()["body"]
        self.assertIn("- [x] Task review: lib, web\n- [ ] Final review: lib, web", text)
        self.assertRegex(text, r"- \[x\] 1\.1 Adopt lib: [0-9a-f]{12}\n- \[x\] 1\.2 Adopt web: alice/web@[0-9a-f]{12}")
        for name in ("lib", "web"):
            with self.subTest(name=name):
                pulls = self.pulls(f"alice/{name}")
                self.assertEqual([(pull["head"]["ref"], pull["draft"]) for pull in pulls], [("chore/epicycle", True)])
                self.assertIn("- Feature: ", pulls[0]["body"])
                self.assertFalse(self.task(name, "1.1" if name == "lib" else "1.2").exists())
        self.assertIn("run: epc worktree squash 1.1 chore/epicycle -m 'chore: adopt the epicycle workflow'",
                      self.ran(result))

    def test_epc_setup_apply_reviewed_task_on_a_first_run_stops_at_the_task_review_and_lands_nothing(self):
        self.adoptable("lib")
        result = self.apply("--adopt", "lib", "--reviewed", "task")
        self.assertIn("pending: the task review of lib, its line", result.stdout)
        self.assertIn("- [ ] Task review: lib\n", self.issue()["body"])
        self.assertFalse(any("squash" in line for line in self.ran(result)))
        self.assertEqual(self.pulls("alice/lib"), [])
        self.assertEqual(result.stdout.splitlines()[-1], "Next, once the task review's findings are settled, run epc "
                                                         "setup --apply --adopt lib --reviewed task")

    def test_epc_setup_apply_reviewed_task_lands_no_commit_the_same_run_added_to_the_waiting_task_branch(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        result = self.apply("--adopt", "lib", "--check", "lib=true", "--reviewed", "task")
        primary = self.ws / "main" / "lib"
        self.assertEqual(self.subject("task/chore/epicycle/1.1", primary), "chore: set the repo's check")
        self.assertIn("- [ ] Task review: lib\n", self.issue()["body"])
        self.assertFalse(any("squash" in line for line in self.ran(result)))
        self.assertEqual(self.pulls("alice/lib"), [])
        self.assertIn("pending: the task review of lib, its line", result.stdout)
        result = self.apply("--adopt", "lib", "--check", "lib=true", "--reviewed", "task")
        self.assertIn("- [x] Task review: lib\n", self.issue()["body"])
        self.assertEqual(len(self.pulls("alice/lib")), 1)

    def test_epc_setup_apply_reviewed_task_with_a_repo_joining_at_the_stop_lands_the_waiting_repo_alone_and_stops_for_the_joining_repos_task_review(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib")
        result = self.apply("--adopt", "lib,web", "--reviewed", "task")
        text = self.issue()["body"]
        self.assertIn("- [x] Task review: lib\n", text)
        self.assertIn("- [ ] Task review: web\n", text)
        self.assertEqual([line for line in self.ran(result) if "squash" in line],
                         ["run: epc worktree squash 1.1 chore/epicycle -m 'chore: adopt the epicycle workflow'"])
        self.assertEqual(len(self.pulls("alice/lib")), 1)
        self.assertEqual(self.pulls("alice/web"), [])
        self.assertIn("pending: the task review of web, its line", result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], "Next, once the task review's findings are settled, run epc "
                                                         "setup --apply --adopt lib,web --reviewed task")

    def test_epc_setup_apply_rerun_after_a_landing_whose_pr_went_unopened_opens_the_pr_without_adding_the_task_again(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        self.host.refuse("/repos/alice/lib/pulls", 500)
        self.apply("--adopt", "lib", "--reviewed", "task")
        self.assertEqual(self.pulls("alice/lib"), [])
        self.assertIn("lib (https://github.com/alice/lib.git): adoption under way: its task landed on chore/epicycle, "
                      "before its PR\n", self.setup())
        self.host.refuse("/repos/alice/lib/pulls", None)
        result = self.apply("--adopt", "lib")
        self.assertEqual(self.ran(result)[0], "run: git push -q -u origin chore/epicycle")
        self.assertFalse(any("worktree add" in line or "squash" in line for line in self.ran(result)))
        self.assertEqual([(pull["head"]["ref"], pull["draft"]) for pull in self.pulls("alice/lib")],
                         [("chore/epicycle", True)])
        self.assertRegex(self.issue()["body"], r"- \[x\] 1\.1 Adopt lib: [0-9a-f]{12}")

    def test_a_repo_joining_the_adoption_later_takes_its_own_reviews_lines_and_an_earlier_checked_line_passes_no_stop_of_it(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib")
        self.apply("--adopt", "lib", "--reviewed", "task")
        result = self.apply("--adopt", "lib,web")
        text = self.issue()["body"]
        self.assertIn("- [x] Task review: lib\n- [ ] Final review: lib\n- [ ] Task review: web\n"
                      "- [ ] Final review: web", text)
        self.assertIn("- [ ] 1.2 Adopt web: ", text)
        self.assertIn("pending: the task review of web, its line", result.stdout)
        self.assertEqual(self.pulls("alice/web"), [])

    def test_epc_setup_apply_runs_epc_sync_and_the_workspaces_epc_install_where_doctor_names_them(self):
        (self.ws / ".epicycle" / "v0.8.0").mkdir()
        (self.ws / "AGENTS.md").write_text("# Workspace\n")
        ran = self.ran(self.apply("--adopt", "none"))
        self.assertEqual(ran, ["run: epc sync", "run: epc install"])
        self.assertFalse((self.ws / ".epicycle" / "v0.8.0").exists())
        self.assertIn("<!-- epicycle:workspace -->", (self.ws / "AGENTS.md").read_text())
        self.assertNotIn("doctor's fix", self.setup("--plan"))

    def test_epc_setup_apply_runs_the_plans_epc_update_at_the_root(self):
        releases = launcher.Releases(self.env["EPICYCLE_REMOTE"], self.env["EPICYCLE_ARCHIVE"], self.dir / "cache")
        newer = launcher.cached_release("v0.10.0", releases)
        result = run(newer / "bin" / "epc", "setup", "--apply", "--adopt", "none", cwd=self.ws, env=self.env,
                     check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ran(result)[0], "run: epc update")
        self.assertEqual(self.config()["version"], "v0.10.0")

    def test_epc_setup_apply_adopts_no_repo_the_answers_leave_out(self):
        self.adoptable("lib")
        web = self.adoptable("web")
        self.apply("--adopt", "lib")
        self.apply("--adopt", "lib", "--reviewed", "task")
        self.assertIn("- Repos: lib\n", self.issue()["body"])
        self.assertNotIn("web", self.issue()["body"])
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")
        self.assertEqual(self.pulls("alice/web"), [])


class FinishTest(AdoptTestCase):
    """epc setup --apply after the landing: lib's PR alice/lib#2, its issue alice/lib#1; web's PR
    alice/web#1."""

    LIB = "https://github.com/alice/lib/pull/2"
    WEB = "https://github.com/alice/web/pull/1"

    def landed(self, *names, checks=True):
        """names adopted through the landing, each with the check true where checks; the last run's
        result."""
        for name in names:
            self.adoptable(name)
        args = ["--adopt", ",".join(names)] + [arg for name in names if checks for arg in ("--check", f"{name}=true")]
        self.apply(*args)
        return self.apply(*args, "--reviewed", "task")

    def check_run(self, repo, number, conclusion="failure", status="completed", ref=None):
        """The check ci of the PR repo#number, or of ref, in the state given."""
        sha = ref or self.host.pulls[repo][number]["head"]["sha"]
        if ref is not None:
            self.host.commit(repo, ref, "2026-01-01T00:00:00Z")
        self.host.check_run(repo, sha, "ci", status=status, conclusion=conclusion, time="2026-01-01T00:00:00Z")

    def merge(self, name, number):
        """The user's merge of name's PR number into main: the bare repo's main at the feature branch."""
        bare = self.github / "alice" / f"{name}.git"
        git("update-ref", "refs/heads/main", git("rev-parse", "refs/heads/chore/epicycle", cwd=bare), cwd=bare)
        self.host.edit(f"alice/{name}", number, merged=True)
        self.host.file(f"alice/{name}", "epicycle.json", "{}")

    def last(self, result):
        return result.stdout.splitlines()[-1]

    def items(self, result, whose):
        prefix = f"  the {whose}: "
        return [line[len(prefix):] for line in result.stdout.splitlines() if line.startswith(prefix)]

    def test_epc_setup_apply_stops_once_for_the_final_review_after_every_landing_and_marks_no_pr_ready_without_reviewed_final(self):
        result = self.landed("lib", "web")
        for run_number in (1, 2):
            with self.subTest(run=run_number):
                lines = result.stdout.splitlines()
                self.assertEqual([line for line in lines if line.startswith("pending:")],
                                 ["pending: the final review of lib, web, its line under Reviews of "
                                  "https://github.com/alice/lib/issues/1"])
                self.assertIn(f"  run deliver's Final review of the feature chore/epicycle across its PRs: {self.LIB}, "
                              f"{self.WEB}", lines)
                self.assertEqual(lines[-1], "Next, once the final review's findings are settled, run epc setup "
                                            "--apply --adopt lib,web --check lib=true --check web=true "
                                            "--reviewed final")
                self.assertEqual([pull["draft"] for pull in self.pulls("alice/lib") + self.pulls("alice/web")],
                                 [True, True])
                self.assertNotIn("pr ready", result.stdout)
                result = self.apply("--adopt", "lib,web", "--check", "lib=true", "--check", "web=true")

    def test_epc_setup_apply_in_a_new_session_reads_the_task_review_line_checked_on_the_issue_and_goes_on_to_the_landing(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib", "--check", "lib=true")
        text = self.issue()["body"]
        self.host.edit("alice/lib", 1, body=text.replace("- [ ] Task review", "- [x] Task review"))
        result = self.apply()
        self.assertIn("run: epc worktree squash 1.1 chore/epicycle -m 'chore: adopt the epicycle workflow'",
                      self.ran(result))
        self.assertEqual(len(self.pulls("alice/lib")), 1)
        self.assertIn("pending: the final review of lib, its line", result.stdout)

    def test_epc_setup_apply_reviewed_final_marks_ready_no_pr_the_same_run_opened(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib", "--check", "lib=true")
        text = self.issue()["body"]
        self.host.edit("alice/lib", 1, body=text.replace("- [ ] Task review", "- [x] Task review"))
        result = self.apply("--reviewed", "final")
        self.assertEqual(len(self.pulls("alice/lib")), 1)
        self.assertTrue(self.pulls("alice/lib")[0]["draft"])
        self.assertNotIn("pr ready", result.stdout)
        self.assertIn("- [ ] Final review: lib\n", self.issue()["body"])
        self.assertIn("pending: the final review of lib, its line", result.stdout)
        self.assertEqual(self.last(result), "Next, once the final review's findings are settled, run epc setup --apply "
                                            "--adopt lib --reviewed final")

    def test_epc_setup_apply_with_checks_pending_names_epc_watch_pr_with_the_prs_number(self):
        self.landed("lib")
        self.check_run("alice/lib", 2, status="in_progress")
        result = self.apply("--reviewed", "final")
        self.assertIn(f"waiting: the checks of {self.LIB} are pending\n", result.stdout)
        self.assertEqual(self.last(result), "Next, run epc watch --pr alice/lib#2; once the checks finish, run epc setup "
                                            "--apply --adopt lib")
        self.assertTrue(self.pulls("alice/lib")[0]["draft"])
        self.assertNotIn("pr ready", result.stdout)

    def test_epc_setup_apply_stops_at_a_failed_check_naming_a_fix_task_within_the_adoptions_files(self):
        self.landed("lib")
        self.check_run("alice/lib", 2)
        result = self.apply("--reviewed", "final")
        lines = result.stdout.splitlines()
        at = lines.index(f"stopped: the checks ci of lib's PR {self.LIB} failed")
        self.assertEqual(lines[at + 1:at + 3], [
            "  fix them in the fix task 1.2 of chore/epicycle, within the adoption's files, which git diff --name-only "
            f"origin/main...chore/epicycle lists in {self.ws / 'main' / 'lib'}:",
            "  epc worktree add --task 1.2 chore/epicycle --repo lib --title 'Fix lib'\"'\"'s checks'; commit the fix "
            f"in {self.task('lib', '1.2')}; epc worktree squash 1.2 chore/epicycle -m 'chore: fix lib'\"'\"'s checks'"])
        self.assertEqual(self.last(result), "Next, fix the failed checks in the fix tasks above, then run epc setup "
                                            "--apply --adopt lib")
        self.assertTrue(self.pulls("alice/lib")[0]["draft"])
        self.assertNotIn("run: epc pr", result.stdout)

    def test_epc_setup_apply_keeps_a_pr_whose_check_fails_on_the_default_branch_too_a_draft_raising_an_epc_pr_needs_item_naming_the_check(self):
        self.landed("lib")
        self.check_run("alice/lib", 2)
        self.check_run("alice/lib", 2, ref="main")
        result = self.apply("--reviewed", "final")
        item = setup.base_failing_item("ci", "main")
        self.assertIn(f"run: epc pr needs {self.LIB} '{item}'", self.ran(result))
        pull = self.pulls("alice/lib")[0]
        self.assertIn(f"- [ ] {item}", pull["body"])
        self.assertTrue(pull["draft"])
        self.assertEqual([held["login"] for held in pull["assignees"]], ["alice"])
        self.assertNotIn("stopped:", result.stdout)
        self.assertIn(f"answer the item on lib's PR {self.LIB}: {item}", self.items(result, "user"))

    def test_epc_setup_apply_reviewed_final_checks_final_review_on_the_issue_and_marks_each_pr_without_an_open_item_ready_once_its_checks_are_done(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib,web", "--check", "lib=true")
        self.apply("--adopt", "lib,web", "--check", "lib=true", "--reviewed", "task")
        result = self.apply("--reviewed", "final")
        self.assertIn("- [x] Task review: lib, web\n- [x] Final review: lib, web", self.issue()["body"])
        self.assertIn(f"run: epc pr ready {self.LIB}", self.ran(result))
        self.assertFalse(self.pulls("alice/lib")[0]["draft"])
        self.assertTrue(self.pulls("alice/web")[0]["draft"])
        self.assertNotIn(f"run: epc pr ready {self.WEB}", self.ran(result))

    def test_epc_setup_apply_ends_with_the_users_items_and_the_agents_stating_why_they_wait_for_the_merge(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib,web", "--check", "lib=true")
        self.apply("--adopt", "lib,web", "--check", "lib=true", "--reviewed", "task")
        result = self.apply("--reviewed", "final")
        command = "epc setup --apply --adopt lib,web"
        self.assertEqual(self.items(result, "user"), [
            f"merge lib's PR {self.LIB}", f"answer the item on web's PR {self.WEB}: {setup.no_check_item('web')}"])
        self.assertEqual(self.items(result, "agent")[0], "arm epc watch --pr alice/lib#2 alice/web#1")
        self.assertEqual(self.items(result, "agent")[-1], f"after the merges, run {command}: it runs epc sync and epc "
                                                         "doctor, and offers epc host setup where the settings differ")
        lines = result.stdout.splitlines()
        self.assertEqual(lines[-2], setup.WHY_MERGE)
        self.assertIn("a repo counts as adopted once epicycle.json is on its default branch", lines[-2])
        self.assertEqual(lines[-1], "Next, run epc watch --pr alice/lib#2 alice/web#1; once the user answers an item or "
                                    f"merges a PR, run {command}")

    def test_epc_setup_apply_lists_gh_auth_login_among_the_users_items_with_the_rerun_after_it_where_gh_holds_no_login(self):
        self.adoptable("lib")
        result = self.apply("--adopt", "lib", env=self.logged_out())
        self.assertIn("log in to GitHub: gh auth login, then the agent reruns epc setup --apply --adopt lib",
                      self.items(result, "user"))
        self.assertEqual(self.last(result), "Next, once the user logged in to GitHub with gh auth login, run epc setup "
                                            "--apply --adopt lib")
        self.assertEqual([path for path, _ in self.host.writes if path != "/stub/gh"], [])

    def test_epc_setup_apply_rerun_after_a_failed_step_completes_the_adoption_with_the_one_open_issue(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib", "--check", "lib=false", ok=False)
        self.apply("--adopt", "lib", "--check", "lib=true")
        self.apply("--reviewed", "task")
        result = self.apply("--reviewed", "final")
        self.assertIn(f"merge lib's PR {self.LIB}", self.items(result, "user"))
        self.assertFalse(self.pulls("alice/lib")[0]["draft"])
        issues = [entry for entry in self.host.issues["alice/lib"].values() if entry["title"] == setup.ISSUE_TITLE]
        self.assertEqual(len(issues), 1)

    def test_epc_setup_apply_resumes_from_a_pr_the_user_reopened(self):
        self.landed("lib")
        self.close("lib", 2)
        result = self.apply("--reviewed", "final")
        self.assertIn(f"reopen lib's PR {self.LIB}: gh pr reopen {self.LIB}, or tell the agent to end lib's adoption",
                      self.items(result, "user"))
        self.assertIn("on the user's word, end lib's adoption: epc setup --apply --end lib", self.items(result, "agent"))
        self.assertNotIn("[x] Final review", self.issue()["body"])
        self.host.edit("alice/lib", 2, state="open")
        result = self.apply("--reviewed", "final")
        self.assertIn("- [x] Final review: lib", self.issue()["body"])
        self.assertFalse(self.pulls("alice/lib")[0]["draft"])

    def test_epc_setup_apply_with_a_pr_the_user_closed_unmerged_and_its_remote_branch_deleted_names_the_reopen_item_and_pushes_nothing(self):
        self.landed("lib")
        self.close("lib", 2)
        bare = self.github / "alice" / "lib.git"
        git("update-ref", "-d", "refs/heads/chore/epicycle", cwd=bare)
        result = self.apply("--reviewed", "final")
        self.assertIn(f"  lib (https://github.com/alice/lib.git): its PR {self.LIB} closed unmerged; the user's item: gh "
                      f"pr reopen {self.LIB}, or on the user's word epc setup --apply --end lib\n", result.stdout)
        self.assertIn(f"reopen lib's PR {self.LIB}: gh pr reopen {self.LIB}, or tell the agent to end lib's adoption",
                      self.items(result, "user"))
        self.assertNotIn("push", result.stdout)
        self.assertEqual(git("branch", "--list", "chore/epicycle", cwd=bare), "")
        self.assertEqual([pull["number"] for pull in self.pulls("alice/lib")], [2])

    def test_epc_setup_apply_in_a_workspace_holding_origins_chore_epicycle_alone_reads_a_pr_the_user_closed_with_its_reopen_item_and_asks_for_no_deletion(self):
        self.landed("lib")
        self.close("lib", 2)
        lib = self.ws / "main" / "lib"
        git("worktree", "remove", "--force", self.ws / "chore-epicycle" / "lib", cwd=lib)
        git("branch", "-q", "-D", "chore/epicycle", cwd=lib)
        self.assertNotEqual(git("rev-parse", "--verify", "-q", "refs/remotes/origin/chore/epicycle", cwd=lib), "")
        result = self.apply("--reviewed", "final")
        self.assertIn(f"  lib (https://github.com/alice/lib.git): its PR {self.LIB} closed unmerged; the user's item: gh "
                      f"pr reopen {self.LIB}, or on the user's word epc setup --apply --end lib\n", result.stdout)
        self.assertIn(f"reopen lib's PR {self.LIB}: gh pr reopen {self.LIB}, or tell the agent to end lib's adoption",
                      self.items(result, "user"))
        self.assertNotIn("delete lib's remote branch", result.stdout)

    def ended(self):
        """lib and web landed, web's PR closed unmerged, then web's adoption ended."""
        self.landed("lib", "web")
        self.close("web", 1)
        return self.apply("--adopt", "lib,web", "--check", "lib=true", "--check", "web=true", "--end", "web")

    def test_epc_setup_apply_end_marks_the_repos_task_line_ended_removes_its_feature_worktree_and_local_branch_names_the_remote_branchs_deletion_as_the_users_item_and_prints_the_continuing_command_without_the_repo_and_its_check(self):
        result = self.ended()
        web = self.ws / "main" / "web"
        self.assertIn("- [x] 1.2 Adopt web: Ended\n", self.issue()["body"])
        self.assertIn("- [x] 1.1 Adopt lib: ", self.issue()["body"])
        self.assertFalse((self.ws / "chore-epicycle" / "web").exists())
        self.assertTrue((self.ws / "chore-epicycle" / "lib").exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")
        self.assertEqual(self.items(result, "user"),
                         [f"delete web's remote branch chore/epicycle: git -C {web} push --no-verify origin --delete "
                          "chore/epicycle"])
        self.assertEqual(self.last(result), "Next, run epc setup --apply --adopt lib --check lib=true")
        self.assertEqual(self.issue()["state"], "open")

    def test_epc_setup_apply_end_runs_the_checkouts_teardown_and_removes_the_feature_folders_peers(self):
        self.adoptable("lib")
        log = self.dir / "teardown.log"
        data = self.config()
        data["repos"]["lib"]["checkout"] = {"teardown": f"pwd >> {log}"}
        self.write_config(data)
        self.apply("--adopt", "lib")
        feature = self.ws / "chore-epicycle"
        (feature / "lib" / "scratch.txt").write_text("uncommitted\n")
        self.assertTrue((feature / "consumer" / ".git").exists())
        self.assertTrue((self.task("consumer", "1.1") / ".git").exists())
        self.apply("--end", "lib")
        self.assertEqual([Path(line).resolve() for line in log.read_text().splitlines()],
                         [self.task("lib", "1.1"), feature / "lib"])
        self.assertFalse(feature.exists())
        self.assertFalse((self.ws / ".tasks" / "chore-epicycle").exists())
        listed = git("worktree", "list", "--porcelain", cwd=self.primary)
        self.assertNotIn("chore-epicycle", listed)
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "lib"), "")

    def test_epc_setup_apply_end_refuses_a_task_folder_holding_another_branch_and_keeps_that_branch(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        task = self.task("lib", "1.1")
        git("switch", "-q", "-c", "feat/precious", cwd=task)
        (task / "precious.txt").write_text("precious\n")
        git("add", "precious.txt", cwd=task)
        git("commit", "-q", "--no-verify", "-m", "feat: keep it", cwd=task)
        head = git("rev-parse", "HEAD", cwd=task)
        result = self.apply("--end", "lib", ok=False)
        self.assertEqual(result.stderr, f"epc setup: {task} has feat/precious checked out in place of "
                                        f"task/chore/epicycle/1.1; switch it back: git -C {task} switch "
                                        "task/chore/epicycle/1.1, then run epc setup --apply --end lib\n")
        self.assertEqual(git("rev-parse", "refs/heads/feat/precious", cwd=self.ws / "main" / "lib"), head)
        self.assertTrue(task.exists())
        self.assertNotIn("Ended", self.issue()["body"])

    def test_epc_setup_apply_end_of_a_repo_whose_pr_is_open_names_the_pr_its_remote_branchs_deletion_closes(self):
        self.landed("lib", "web")
        result = self.apply("--end", "web")
        web = self.ws / "main" / "web"
        self.assertEqual(self.items(result, "user"),
                         [f"delete web's remote branch chore/epicycle, which closes its PR {self.WEB}: git -C {web} push "
                          "--no-verify origin --delete chore/epicycle"])

    def test_epc_setup_apply_end_removes_the_ended_repos_fix_task_worktree_its_peers_and_its_branch_and_epc_sync_then_removes_the_merged_feature_folder(self):
        self.landed("lib", "web")
        self.check_run("alice/web", 1)
        self.apply("--reviewed", "final")
        run(EPC, "worktree", "add", "--task", "1.3", "chore/epicycle", "--repo", "web", "--title", "Fix web's checks",
            cwd=self.ws, env=self.env)
        fix = self.task("web", "1.3").parent
        self.assertTrue((fix / "lib" / ".git").exists())
        self.close("web", 1)
        result = self.apply("--end", "web")
        web, lib = self.ws / "main" / "web", self.ws / "main" / "lib"
        self.assertIn("marked web's task line and that of its fix task 1.3 Ended on "
                      "https://github.com/alice/lib/issues/1\n", result.stdout)
        self.assertIn("- [ ] 1.3 Fix web's checks: Ended", self.issue()["body"])
        self.assertFalse(fix.exists())
        for checkout in (web, lib):
            self.assertNotIn(str(fix), git("worktree", "list", "--porcelain", cwd=checkout))
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")
        git("update-ref", "-d", "refs/heads/chore/epicycle", cwd=self.github / "alice" / "web.git")
        self.merge("lib", 2)
        result = self.apply("--adopt", "lib", "--check", "lib=true")
        self.assertIn("run: epc sync", self.ran(result))
        self.assertFalse((self.ws / "chore-epicycle").exists())
        self.assertFalse((self.ws / ".tasks" / "chore-epicycle").exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=lib), "")

    def test_epc_setup_apply_end_rerun_after_a_fix_task_peers_teardown_failed_removes_that_folder(self):
        self.landed("lib", "web")
        self.check_run("alice/web", 1)
        self.apply("--reviewed", "final")
        run(EPC, "worktree", "add", "--task", "1.3", "chore/epicycle", "--repo", "web", "--title", "Fix web's checks",
            cwd=self.ws, env=self.env)
        fix = self.task("web", "1.3").parent
        flag = self.dir / "teardown-fails"
        flag.write_text("")
        peer = fix / "lib" / "epicycle.json"
        data = json.loads(peer.read_text())
        data["checkout"] = {"teardown": f"test ! -e {flag}"}
        peer.write_text(json.dumps(data))
        self.close("web", 1)
        result = self.apply("--end", "web", ok=False)
        self.assertIn("then rerun epc setup --apply --end web", result.stderr)
        self.assertTrue((fix / "web").exists())
        self.assertTrue((fix / "lib").exists())
        flag.unlink()
        result = self.apply("--end", "web")
        self.assertIn("ended web's adoption; web stays a guest", result.stdout)
        self.assertFalse(fix.exists())
        for name in ("web", "lib"):
            self.assertNotIn(str(fix), git("worktree", "list", "--porcelain", cwd=self.ws / "main" / name))
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "web"), "")

    def test_epc_setup_apply_end_rerun_after_a_fix_task_branchs_deletion_failed_deletes_that_branch(self):
        self.landed("lib", "web")
        self.check_run("alice/web", 1)
        self.apply("--reviewed", "final")
        run(EPC, "worktree", "add", "--task", "1.3", "chore/epicycle", "--repo", "web", "--title", "Fix web's checks",
            cwd=self.ws, env=self.env)
        web = self.ws / "main" / "web"
        lock = web / ".git" / "refs" / "heads" / "task" / "chore" / "epicycle" / "1.3.lock"
        lock.write_text("")
        self.close("web", 1)
        self.apply("--end", "web", ok=False)
        self.assertFalse(self.task("web", "1.3").parent.exists())
        self.assertEqual(git("branch", "--list", "task/*", cwd=web), "task/chore/epicycle/1.3")
        lock.unlink()
        result = self.apply("--end", "web")
        self.assertIn("ended web's adoption; web stays a guest", result.stdout)
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")

    def test_epc_setup_apply_end_names_only_the_fix_task_lines_it_marked_ended(self):
        self.landed("lib", "web")
        self.check_run("alice/web", 1)
        self.apply("--reviewed", "final")
        run(EPC, "worktree", "add", "--task", "1.3", "chore/epicycle", "--repo", "web", "--title", "Fix web's checks",
            cwd=self.ws, env=self.env)
        web = self.ws / "main" / "web"
        for task in (worktree.MERGE_TASK, "1.4"):
            git("worktree", "add", "-q", "-b", f"task/chore/epicycle/{task}", str(self.task("web", task)),
                "chore/epicycle", cwd=web)
        self.close("web", 1)
        result = self.apply("--end", "web")
        self.assertIn("marked web's task line and that of its fix task 1.3 Ended on "
                      "https://github.com/alice/lib/issues/1\n", result.stdout)
        self.assertNotIn("1.4", self.issue()["body"])
        for task in ("1.3", worktree.MERGE_TASK, "1.4"):
            self.assertFalse(self.task("web", task).parent.exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=web), "")

    def test_epc_setup_apply_end_refuses_a_fix_task_worktree_of_the_ended_repo_holding_another_branch(self):
        self.landed("lib", "web")
        self.check_run("alice/web", 1)
        self.apply("--reviewed", "final")
        run(EPC, "worktree", "add", "--task", "1.3", "chore/epicycle", "--repo", "web", "--title", "Fix web's checks",
            cwd=self.ws, env=self.env)
        fix = self.task("web", "1.3")
        git("switch", "-q", "-c", "feat/precious", cwd=fix)
        self.close("web", 1)
        result = self.apply("--end", "web", ok=False)
        self.assertEqual(result.stderr, f"epc setup: {fix} has feat/precious checked out in place of "
                                        f"task/chore/epicycle/1.3; switch it back: git -C {fix} switch "
                                        "task/chore/epicycle/1.3, then run epc setup --apply --end web\n")
        self.assertTrue(fix.exists())
        self.assertNotIn("Ended", self.issue()["body"])
        self.assertNotEqual(git("branch", "--list", "task/chore/epicycle/1.3", cwd=self.ws / "main" / "web"), "")

    def test_epc_setup_apply_rerun_after_end_completes_the_other_repos_adoption(self):
        self.ended()
        result = self.apply("--adopt", "lib", "--check", "lib=true", "--reviewed", "final")
        self.assertIn("- [x] Final review: lib\n- [ ] Final review: web\n", self.issue()["body"])
        self.assertFalse(self.pulls("alice/lib")[0]["draft"])
        self.assertIn(f"merge lib's PR {self.LIB}", self.items(result, "user"))
        self.assertIn("delete web's remote branch chore/epicycle: ", "\n".join(self.items(result, "user")))
        self.assertNotIn(self.WEB, result.stdout)

    def test_epc_setup_apply_with_adopt_naming_an_ended_repo_prints_the_new_plan_and_stops(self):
        self.ended()
        before = snapshot(self.ws)
        result = self.apply("--adopt", "lib,web")
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], "the plan changed: web's adoption is Ended")
        self.assertEqual(lines[-1], PLAN_CLOSING + "epc setup --apply --adopt lib")
        self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)

    def test_epc_setup_apply_end_of_the_issues_last_repo_closes_the_issue_as_not_planned_and_a_new_adoption_opens_a_new_issue(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        result = self.apply("--end", "lib")
        self.assertEqual((self.issue()["state"], self.issue()["state_reason"]), ("closed", "not_planned"))
        self.assertIn("closed the adoption issue https://github.com/alice/lib/issues/1 as not planned\n", result.stdout)
        self.assertFalse(self.task("lib", "1.1").exists())
        self.assertEqual(git("branch", "--list", "chore/epicycle", "task/*", cwd=self.ws / "main" / "lib"), "")
        result = self.apply("--adopt", "lib")
        self.assertIn("pending: the task review of lib, its line under Reviews of https://github.com/alice/lib/issues/2",
                      result.stdout)
        self.assertEqual(self.issue(number=2)["state"], "open")

    def test_epc_setup_plan_and_apply_for_a_repo_whose_origin_holds_chore_epicycle_name_the_users_deletion_item_and_open_no_issue(self):
        self.landed("lib")
        self.close("lib", 2)
        self.apply("--end", "lib")
        lib = self.ws / "main" / "lib"
        self.assertEqual(git("branch", "--list", "-r", "origin/chore/epicycle", cwd=lib), "")
        item = f"delete lib's remote branch chore/epicycle: git -C {lib} push --no-verify origin --delete chore/epicycle"
        closing = "the user deletes the remote branch chore/epicycle of lib, run epc setup --apply --adopt lib"
        out = self.setup("--plan", "--adopt", "lib").splitlines()
        self.assertEqual(out[out.index("the plan:") + 1], f"  the user's item, before every step: {item}")
        self.assertEqual(out[-1], f"Show the user this plan; once they confirm and {closing}")
        self.assertIn("wait on its checks: epc watch --pr <n>", "\n".join(out))
        self.assertNotIn("alice/lib#2", "\n".join(out))
        before = snapshot(self.ws)
        result = self.apply("--adopt", "lib")
        self.assertIn("stopped before the adoption's issue: the origin of lib holds chore/epicycle, which no open "
                      "adoption owns\n", result.stdout)
        self.assertEqual(self.items(result, "user"), [item])
        self.assertEqual(self.last(result), f"Next, once {closing}")
        self.assertEqual(self.ran(result), [])
        self.assertEqual(snapshot(self.ws), before)
        self.assertEqual([entry["state"] for entry in self.host.issues["alice/lib"].values()
                          if entry["title"] == setup.ISSUE_TITLE], ["closed"])
        run("git", "push", "-q", "--no-verify", "origin", "--delete", "chore/epicycle", cwd=lib, env=self.env)
        result = self.apply("--adopt", "lib")
        self.assertIn("opened the adoption issue https://github.com/alice/lib/issues/3\n", result.stdout)
        self.assertIn("pending: the task review of lib", result.stdout)
        result = self.apply("--adopt", "lib", "--reviewed", "task")
        self.assertIn("  lib (https://github.com/alice/lib.git): adoption under way: its draft PR "
                      "https://github.com/alice/lib/pull/4\n", result.stdout)
        self.assertEqual([(pull["number"], pull["state"], pull["draft"]) for pull in self.pulls("alice/lib")],
                         [(2, "closed", True), (4, "open", True)])

    def unread_landed(self, env=None, deny=False):
        """The output of --plan, then of --apply, for lib landed, its adoption issue then unread: env
        logged out, or the issue list failing where deny."""
        self.landed("lib")
        if deny:
            self.host.deny("/repos/alice/lib/issues", 500, "down")
        return self.setup("--plan", "--adopt", "lib", env=env), self.apply("--adopt", "lib", env=env)

    def test_epc_setup_plan_and_apply_for_a_landed_repo_with_gh_logged_out_name_no_deletion_item(self):
        plan, result = self.unread_landed(self.logged_out())
        for out in (plan, result.stdout):
            self.assertNotIn("delete lib's remote branch", out)
            self.assertNotIn("no open adoption owns", out)
        self.assertEqual(plan.splitlines()[-1], "Show the user this plan; once they confirm, run epc setup --apply "
                                                "--adopt lib")
        self.assertIn("  the adoption issue waits for gh auth login: setup reads it then, resuming an adoption under "
                      "way\n", plan)
        self.assertEqual(self.last(result), "Next, once the user logged in to GitHub with gh auth login, run epc setup "
                                            "--apply --adopt lib")
        self.assertEqual([pull["state"] for pull in self.pulls("alice/lib")], ["open"])

    def test_epc_setup_plan_and_apply_for_a_landed_repo_whose_issue_list_fails_name_no_deletion_item(self):
        plan, result = self.unread_landed(deny=True)
        for out in (plan, result.stdout):
            self.assertNotIn("delete lib's remote branch", out)
            self.assertNotIn("no open adoption owns", out)
        self.assertEqual(plan.splitlines()[-1], "Show the user this plan; once they confirm, run epc setup --apply "
                                                "--adopt lib")
        self.assertIn("; run epc setup --plan again once GitHub answers\n", plan)
        self.assertEqual(self.last(result), "Next, once GitHub answers, run epc setup --apply --adopt lib")
        self.assertEqual([pull["state"] for pull in self.pulls("alice/lib")], ["open"])

    def failing_pulls(self):
        """lib's PR list failing from the next run's second read on, after the adoption issue's."""
        pulls = "/repos/alice/lib/pulls"
        self.host.deny(pulls, None)
        self.host.after_read(pulls, lambda: self.host.deny(pulls, 500, "down"))

    def without_feature_branch(self, name):
        """name's feature worktree and local feature branch removed; its origin keeps the branch."""
        primary = self.ws / "main" / name
        git("worktree", "remove", "--force", self.ws / "chore-epicycle" / name, cwd=primary)
        git("branch", "-q", "-D", "chore/epicycle", cwd=primary)

    def assert_waits_on_github(self, plan, result, plan_last):
        """plan and result's output name no deletion item, read lib as unread, and close on GitHub."""
        for out in (plan, result.stdout):
            self.assertNotIn("delete lib's remote branch", out)
            self.assertNotIn("no open adoption owns", out)
            self.assertIn("  lib (https://github.com/alice/lib.git): its PRs are unread on GitHub: 500 ", out)
        self.assertEqual(plan.splitlines()[-1], plan_last)
        self.assertEqual(self.last(result), "Next, once GitHub answers, run epc setup --apply --adopt lib")
        self.assertEqual(self.ran(result), [])

    def test_epc_setup_plan_and_apply_for_an_open_adoptions_repo_whose_pr_read_fails_with_no_local_feature_branch_name_no_deletion_item(self):
        self.landed("lib")
        self.without_feature_branch("lib")
        self.failing_pulls()
        plan = self.setup("--plan", "--adopt", "lib")
        self.failing_pulls()
        result = self.apply("--adopt", "lib")
        self.assert_waits_on_github(plan, result, "Next, once GitHub answers, run epc setup --apply --adopt lib")
        self.assertEqual([pull["state"] for pull in self.pulls("alice/lib")], ["open"])

    def test_epc_setup_plan_and_apply_for_a_repo_no_open_adoption_lists_whose_pr_read_fails_name_no_deletion_item(self):
        self.landed("lib")
        self.without_feature_branch("lib")
        self.host.edit("alice/lib", 1, state="closed")
        self.failing_pulls()
        plan = self.setup("--plan", "--adopt", "lib")
        self.failing_pulls()
        result = self.apply("--adopt", "lib")
        self.assert_waits_on_github(plan, result, "Show the user this plan; once they confirm, run epc setup --apply "
                                                  "--adopt lib")
        self.assertEqual(list(self.host.issues["alice/lib"]), [1, 2])
        self.assertEqual([pull["state"] for pull in self.pulls("alice/lib")], ["open"])

    def test_epc_setup_plan_and_apply_for_an_open_adoptions_repo_with_no_pr_whose_origin_holds_chore_epicycle_name_the_deletion_item(self):
        self.landed("lib")
        self.without_feature_branch("lib")
        del self.host.pulls["alice/lib"][2]
        lib = self.ws / "main" / "lib"
        item = f"delete lib's remote branch chore/epicycle: git -C {lib} push --no-verify origin --delete chore/epicycle"
        out = self.setup("--plan", "--adopt", "lib").splitlines()
        self.assertEqual(out[out.index("the plan:") + 1], f"  the user's item, before every step: {item}")
        result = self.apply("--adopt", "lib")
        self.assertIn("stopped before lib's first step: the origin of lib holds chore/epicycle", result.stdout)
        self.assertEqual(self.items(result, "user"), [item])
        self.assertEqual(self.ran(result), [])

    def test_epc_setup_apply_reviewed_task_for_a_repo_whose_pr_read_fails_names_the_unread_and_waits_on_github(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        self.failing_pulls()
        result = self.apply("--adopt", "lib", "--reviewed", "task")
        self.assertIn("  lib (https://github.com/alice/lib.git): adoption under way: its task branch "
                      "task/chore/epicycle/1.1; its PRs are unread on GitHub: 500 ", result.stdout)
        self.assertEqual(self.last(result), "Next, once GitHub answers, run epc setup --apply --adopt lib")
        self.assertEqual(self.ran(result), [])
        self.assertIn("- [ ] Task review: lib", self.issue()["body"])
        self.assertEqual(self.pulls("alice/lib"), [])

    def test_epc_setup_apply_raises_no_item_whose_text_needs_attention_holds_checked_or_not(self):
        self.landed("lib")
        self.check_run("alice/lib", 2)
        self.check_run("alice/lib", 2, ref="main")
        self.apply("--reviewed", "final")
        item = setup.base_failing_item("ci", "main")
        for mark in (" ", "x"):
            with self.subTest(mark=mark):
                text = self.pulls("alice/lib")[0]["body"]
                self.host.edit("alice/lib", 2, body=text.replace(f"- [ ] {item}", f"- [{mark}] {item}"))
                result = self.apply()
                self.assertNotIn("run: epc pr needs", result.stdout)
                self.assertEqual(self.pulls("alice/lib")[0]["body"].count(item), 1)

    def test_epc_setup_apply_lists_as_the_agents_items_acting_on_each_answered_item_epc_pr_needs_done_and_the_rerun_that_marks_the_pr_ready(self):
        result = self.landed("lib", checks=False)
        result = self.apply("--reviewed", "final")
        self.assertIn("act on each item the user answers, then epc pr needs <item> --done <text>, then rerun epc setup "
                      "--apply --adopt lib to mark the PR ready", self.items(result, "agent"))

    def test_epc_setup_apply_runs_epc_sync_for_a_merged_repo_and_keeps_the_others_items_where_one_pr_merged_and_another_is_pending(self):
        self.landed("lib", "web")
        self.apply("--reviewed", "final")
        self.merge("lib", 2)
        result = self.apply()
        self.assertIn("run: epc sync", self.ran(result))
        self.assertTrue((self.ws / "main" / "lib" / "epicycle.json").is_file())
        self.assertIn(f"merge web's PR {self.WEB}", self.items(result, "user"))
        self.assertNotIn(f"merge lib's PR {self.LIB}", self.items(result, "user"))
        self.assertEqual(self.issue()["state"], "open")

    def test_epc_setup_apply_after_the_users_merges_runs_epc_sync_and_epc_doctor_and_offers_epc_host_setup_where_the_settings_differ(self):
        self.landed("lib")
        self.apply("--reviewed", "final")
        self.merge("lib", 2)
        self.host.settings("alice/lib", reported=["test"], allow_squash_merge=True)
        result = self.apply()
        self.assertEqual(self.ran(result)[:2], ["run: epc sync", "run: epc doctor"])
        self.assertIn("  the user runs epc host setup to apply the kit's settings to main/lib, whose settings differ\n",
                      result.stdout)

    def test_epc_setup_apply_reviewed_final_of_some_repos_checks_a_line_of_theirs_alone_and_a_pr_reopened_later_stops_for_its_own_final_review(self):
        self.landed("lib", "web")
        self.close("web", 1)
        self.apply("--reviewed", "final")
        self.assertIn("- [x] Final review: lib\n- [ ] Final review: web\n", self.issue()["body"])
        self.assertFalse(self.pulls("alice/lib")[0]["draft"])
        self.host.edit("alice/web", 1, state="open")
        for result in (self.apply(), self.run_setup()):
            with self.subTest(args=result.args):
                self.assertIn("pending: the final review of web, its line under Reviews of "
                              "https://github.com/alice/lib/issues/1\n", result.stdout)
        self.assertTrue(self.pulls("alice/web")[0]["draft"])
        self.apply("--reviewed", "task")
        self.assertIn("- [x] Final review: lib\n- [ ] Final review: web\n", self.issue()["body"])
        self.assertTrue(self.pulls("alice/web")[0]["draft"])

    def test_epc_setup_apply_rerun_after_the_fix_task_was_added_names_the_same_task(self):
        self.landed("lib")
        self.check_run("alice/lib", 2)
        self.apply("--reviewed", "final")
        run(EPC, "worktree", "add", "--task", "1.2", "chore/epicycle", "--repo", "lib", "--title", "Fix lib's checks",
            cwd=self.ws, env=self.env)
        lines = self.apply().stdout.splitlines()
        at = lines.index(f"stopped: the checks ci of lib's PR {self.LIB} failed")
        self.assertTrue(lines[at + 1].startswith("  fix them in the fix task 1.2 of chore/epicycle"), lines[at + 1])
        self.assertEqual(lines[at + 2], f"  commit the fix in {self.task('lib', '1.2')}; epc worktree squash 1.2 "
                                        "chore/epicycle -m 'chore: fix lib'\"'\"'s checks'")

    def test_epc_setup_apply_rerun_after_a_failure_after_the_landing_completes_the_adoption(self):
        self.landed("lib")
        sha = self.pulls("alice/lib")[0]["head"]["sha"]
        path = f"/repos/alice/lib/commits/{sha}/check-runs"
        self.host.deny(path, 500, "down")
        result = self.apply("--reviewed", "final", ok=False)
        self.assertRegex(result.stderr, r"epc setup: the checks of https://github.com/alice/lib/pull/2 went unread: "
                                        r"500 .*; run epc setup --apply --adopt lib\n")
        self.assertTrue(self.pulls("alice/lib")[0]["draft"])
        self.host.deny(path, None)
        result = self.apply("--reviewed", "final")
        self.assertIn(f"run: epc pr ready {self.LIB}", self.ran(result))
        self.assertFalse(self.pulls("alice/lib")[0]["draft"])

    def test_epc_setup_apply_after_the_landing_closes_with_the_next_steps_command_and_only_a_plan_with_nothing_yet_run_closes_with_the_confirm_line(self):
        self.adoptable("lib")
        self.assertTrue(self.setup("--plan", "--adopt", "lib").splitlines()[-1].startswith(PLAN_CLOSING))
        self.apply("--adopt", "lib", "--check", "lib=true")
        self.assertEqual(self.setup("--plan").splitlines()[-1], "Next, once the task review's findings are settled, "
                                                               "run epc setup --apply --adopt lib --reviewed task")
        result = self.apply("--adopt", "lib", "--check", "lib=true", "--reviewed", "task")
        self.assertEqual(self.last(result), "Next, once the final review's findings are settled, run epc setup --apply "
                                            "--adopt lib --check lib=true --reviewed final")
        self.assertEqual(self.setup("--plan").splitlines()[-1], "Next, once the final review's findings are settled, "
                                                               "run epc setup --apply --adopt lib --reviewed final")
        self.assertEqual(self.setup().splitlines()[-1], "Next, once the final review's findings are settled, "
                                                        "run epc setup --apply --reviewed final")
        result = self.apply("--reviewed", "final")
        self.assertTrue(self.last(result).startswith("Next, run epc watch --pr alice/lib#2; "), self.last(result))


class RefusedWriteTest(AdoptTestCase):
    def test_epc_setup_apply_with_the_issues_creation_refused_prints_one_line_naming_the_rerun_and_a_410_names_turning_on_issues(self):
        self.adoptable("lib")
        self.host.refuse("/repos/alice/lib/issues", 500)
        result = self.apply("--adopt", "lib", ok=False)
        self.assertRegex(result.stderr, r"\Aepc setup: the adoption issue of alice/lib went unwritten: 500 [^\n]*; "
                                        r"run epc setup --apply --adopt lib\n\Z")
        self.host.refuse("/repos/alice/lib/issues", 410)
        result = self.apply("--adopt", "lib", ok=False)
        self.assertRegex(result.stderr, r"\Aepc setup: the adoption issue of alice/lib went unwritten: 410 [^\n]*; "
                                        r"turn on Issues in alice/lib's settings, then run epc setup --apply --adopt "
                                        r"lib\n\Z")
        self.assertNotIn("alice/lib", self.host.issues)
        self.host.refuse("/repos/alice/lib/issues", None)
        self.apply("--adopt", "lib")
        self.assertEqual(self.issue()["title"], setup.ISSUE_TITLE)

    def test_epc_setup_apply_with_the_reviews_tick_refused_prints_one_line_naming_the_rerun_with_reviewed(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        self.host.refuse("/repos/alice/lib/issues/1", 500)
        result = self.apply("--adopt", "lib", "--reviewed", "task", ok=False)
        self.assertRegex(result.stderr, r"\Aepc setup: the check of the task review of lib on "
                                        r"https://github.com/alice/lib/issues/1 went unwritten: 500 [^\n]*; "
                                        r"run epc setup --apply --adopt lib --reviewed task\n\Z")
        self.assertEqual(self.pulls("alice/lib"), [])
        self.host.refuse("/repos/alice/lib/issues/1", None)
        result = self.apply("--adopt", "lib")
        self.assertIn("pending: the task review of lib, its line", result.stdout)
        self.assertEqual(self.pulls("alice/lib"), [])
        self.apply("--adopt", "lib", "--reviewed", "task")
        self.assertIn("- [x] Task review: lib\n", self.issue()["body"])

    def test_epc_setup_apply_rerun_after_a_refused_task_review_tick_stops_for_the_review_of_a_branch_the_run_moved(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib,web")
        self.host.refuse("/repos/alice/lib/issues/1", 500)
        result = self.apply("--adopt", "lib,web", "--check", "web=true", "--reviewed", "task", ok=False)
        self.assertTrue(result.stderr.endswith("; run epc setup --apply --adopt lib,web --check web=true\n"),
                        result.stderr)
        self.host.refuse("/repos/alice/lib/issues/1", None)
        result = self.apply("--adopt", "lib,web", "--check", "web=true")
        self.assertIn("pending: the task review of lib, web, its line", result.stdout)
        self.assertEqual((self.pulls("alice/lib"), self.pulls("alice/web")), ([], []))
        self.assertIn("- [ ] Task review: lib, web\n", self.issue()["body"])

    def test_epc_setup_apply_rerun_after_a_refused_task_review_tick_stops_for_the_review_of_a_repo_joining_in_the_run(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib")
        patch = self.host.server.patch

        def refuse_after_joining(path, data):
            patch(path, data)
            if "- [ ] Task review: web" in data.get("body", ""):
                self.host.refuse("/repos/alice/lib/issues/1", 500)

        self.host.server.patch = refuse_after_joining
        result = self.apply("--adopt", "lib,web", "--reviewed", "task", ok=False)
        self.assertTrue(result.stderr.endswith("; run epc setup --apply --adopt lib,web\n"), result.stderr)
        self.host.server.patch = patch
        self.host.refuse("/repos/alice/lib/issues/1", None)
        result = self.apply("--adopt", "lib,web")
        self.assertIn("pending: the task review of lib, web, its line", result.stdout)
        self.assertEqual((self.pulls("alice/lib"), self.pulls("alice/web")), ([], []))

    def test_epc_setup_apply_with_a_host_read_failing_prints_one_line_naming_the_rerun(self):
        self.adoptable("lib")
        self.apply("--adopt", "lib")
        self.host.after_read("/repos/alice/lib/issues/1", lambda: self.host.deny("/repos/alice/lib/issues/1", 500))
        result = self.apply("--adopt", "lib", ok=False)
        self.assertRegex(result.stderr, r"\Aepc setup: 500 [^\n]*/repos/alice/lib/issues/1; "
                                        r"run epc setup --apply --adopt lib\n\Z")

    def test_epc_setup_apply_end_with_the_issues_edit_refused_prints_one_line_naming_the_rerun(self):
        self.adoptable("lib")
        self.adoptable("web")
        self.apply("--adopt", "lib,web")
        self.host.refuse("/repos/alice/lib/issues/1", 500)
        result = self.apply("--end", "web", ok=False)
        self.assertRegex(result.stderr, r"\Aepc setup: web's task line Ended on https://github.com/alice/lib/issues/1 "
                                        r"went unwritten: 500 [^\n]*; run epc setup --apply --end web\n\Z")
        self.assertTrue(self.task("web", "1.2").exists())
        self.host.refuse("/repos/alice/lib/issues/1", None)
        self.apply("--end", "web")
        self.assertIn("1.2 Adopt web: Ended\n", self.issue()["body"])


class DoctorLineTest(unittest.TestCase):
    def test_each_doctor_line_setup_reads_matches_its_pattern(self):
        loader = importlib.machinery.SourceFileLoader("epc_script", str(EPC))
        epc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(epc)
        github = provider.PROVIDERS[0]
        root = Path(tempfile.mkdtemp(dir=TMP))
        (root / "epicycle.json").write_text(json.dumps({"repos": {}}))
        (root / ".epicycle" / "v0.1.0").mkdir(parents=True)
        differs, unread, _ = github.repo_fields("alice/app", {"allow_merge_commit": False, "allow_squash_merge": 1},
                                                github.REPO_SETTINGS[:2])
        found = types.SimpleNamespace(differs=tuple(differs), unread=tuple(unread))
        ws = layout.Workspace(root, {"app": {"remotes": {"origin": GITHUB_URL}}}, "v0.9.0", None)
        with mock.patch.object(epc, "repo_settings", return_value=(None, "alice/app", found)):
            settings = epc.settings_lines(ws, "app", "main/app", {})
        with mock.patch.object(layout, "moved_worktrees", return_value=[(root / "feat-x" / "app", "/elsewhere")]):
            moved = epc.moved_worktrees(ws, "app", "main/app")
        stale = types.SimpleNamespace(stale=("CLAUDE.md, which differs",), notes=())
        with mock.patch.object(epc, "workspace_pin_problems", return_value=([], root)), \
                mock.patch.object(epc.harness, "Harness", return_value=mock.Mock(write=lambda: stale)):
            harness = [line for line in epc.workspace_doctor(layout.Workspace(root, {}, "v0.9.0", None))[0]
                       if line.startswith("the harness's")]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            epc.report(["a problem"], ["a notice"], "v0.9.0")
            epc.report([], [], "v0.9.0")
        lines = {
            "prefix": out.getvalue().splitlines() + err.getvalue().splitlines(),
            "failed": [err.getvalue().splitlines()[-1].removeprefix("epc doctor: ")],
            "ok": [out.getvalue().splitlines()[-1]],
            "sync": epc.unused_versions(layout.Workspace(root, {}, "v0.9.0", None)) + moved,
            "install": epc.workspace_pin_problems(layout.Workspace(root, {}, None, None))[0] + harness,
            "differs": settings[:1],
            "unread": settings[1:] + epc.settings_lines(ws, "app", "main/app", {github.name: "no token"}),
            "no check": [f"main/app: {config.no_check('app', Path('main/app'))}"],
        }
        self.assertEqual(set(lines), set(setup.DOCTOR))
        self.assertEqual((len(lines["sync"]), len(lines["install"])), (2, 2))
        for name, found in lines.items():
            with self.subTest(pattern=name):
                self.assertTrue(found)
                for line in found:
                    self.assertTrue(setup.DOCTOR[name].search(line), line)

if __name__ == "__main__":
    unittest.main()
