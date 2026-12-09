"""epc setup outside a workspace (bin/epc, lib/epicycle/setup.py): its questions and its plan.

Each test builds a folder in a temporary directory, its repos cloned from local bare remotes, and
runs epc setup against the GitHub stub (tests/hoststub.py), a stub gh first on PATH.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from hoststub import HostStub
from test_clone import snapshot
from test_epicycle import ENV, EPC, ROOT, git, git_reporting, run

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import setup  # noqa: E402

GITHUB_URL = "https://github.com/alice/app.git"
CLOSING = "Ask the user all of them in one message, then run epc setup --plan <flags>."
PLAN_CLOSING = "Show the user this plan; once they confirm, run "


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-setup-test.")).resolve()


def tearDownModule():
    shutil.rmtree(TMP)


class SetupTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
