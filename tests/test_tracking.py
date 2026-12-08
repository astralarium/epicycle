"""The feature issue's task lines (lib/epicycle/tracking.py) as epc worktree add --task, epc
worktree squash and epc sync keep them, against a stub GitHub API on 127.0.0.1."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from hoststub import HostStub  # noqa: E402

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import tracking  # noqa: E402

REPO, LIB = "owner/repo", "owner/lib"
ISSUE = f"/repos/{REPO}/issues/18"
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "GH_"))}
ENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
           GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
COMMIT = re.compile(r"[0-9a-f]{12}")


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=ENV).stdout.strip()


class TaskLineTest(unittest.TestCase):
    def test_a_line_without_a_status_keeps_its_text_as_its_title_on_moving_forward(self):
        self.assertEqual(tracking.put("## Tasks\n\n- [ ] 1 Write the docs", "1", tracking.STARTED, "In progress"),
                         "## Tasks\n\n- [ ] 1 Write the docs: In progress")

    def test_an_unchecked_status_other_than_planned_counts_as_in_progress(self):
        text = "## Tasks\n\n- [ ] 1 First: Review 1"
        self.assertEqual(tracking.put(text, "1", tracking.STARTED, "In progress"), text)
        self.assertEqual(tracking.put(text, "1", tracking.DONE, "0123456789ab"), "## Tasks\n\n- [x] 1 First: 0123456789ab")

    def test_a_tasks_name_ends_at_a_colon(self):
        self.assertEqual(tracking.put("## Tasks\n\n- [ ] 3: Planned", "3", tracking.STARTED, "In progress"),
                         "## Tasks\n\n- [ ] 3: In progress")

    def test_a_new_line_follows_the_last_task_line(self):
        self.assertEqual(tracking.put("## Tasks\n\n- [ ] 1 First: Planned\n\nNotes.\n\n## Decisions", "2",
                                      tracking.DONE, "0123456789ab", "Second"),
                         "## Tasks\n\n- [ ] 1 First: Planned\n- [x] 2 Second: 0123456789ab\n\nNotes.\n\n## Decisions")

    def test_a_new_line_follows_the_nested_lines_of_the_last_task_line(self):
        self.assertEqual(tracking.put("## Tasks\n\n- [ ] 1 A: Planned\n  - a note on 1\n\nNotes.", "2", tracking.STARTED,
                                      "In progress", "B"),
                         "## Tasks\n\n- [ ] 1 A: Planned\n  - a note on 1\n- [ ] 2 B: In progress\n\nNotes.")

    def test_a_body_without_the_tasks_section_gains_it_at_its_end(self):
        self.assertEqual(tracking.put("## Aim\n\nAn aim.\n", "2", tracking.STARTED, "In progress", "Second"),
                         "## Aim\n\nAn aim.\n\n## Tasks\n\n- [ ] 2 Second: In progress")


class TrackingTest(unittest.TestCase):
    def setUp(self):
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.ws = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.ws)])
        for repo in (REPO, LIB):
            self.host.repo(repo)
            self.host.permission(repo, "alice", "write")

    def workspace(self, *names):
        """A workspace of names, each origin on github.com in its config, its primary cloned from a
        local bare remote."""
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {
            name: {"remotes": {"origin": f"https://github.com/owner/{name}.git"}, "check": "true"}
            for name in names}}))
        for name in names:
            remote, source = self.ws / ".remotes" / f"{name}.git", self.ws / ".remotes" / f"{name}-source"
            git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.ws)
            git("init", "-q", "-b", "main", str(source), cwd=self.ws)
            git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=source)
            git("push", "-q", str(remote), "main", cwd=source)
            git("clone", "-q", str(remote), str(self.ws / "main" / name), cwd=self.ws)

    def epc(self, *args, ok=True, env=None):
        run = subprocess.run([sys.executable, "-B", str(ROOT / "bin" / "epc"), *args], cwd=self.ws,
                             env={**ENV, **self.host.env(), **(env or {})}, capture_output=True, text=True,
                             timeout=120)
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def feature_issue(self, body="## Tasks\n\n- [ ] 1 First: Planned", number=18, branch="feat/x", repo=REPO,
                      author="alice"):
        self.host.issue(repo, number, author, title=f"`{branch}`: a feature", body=body)

    def body(self, path=ISSUE):
        return self.host.answers[path]["body"]

    def commit(self, checkout, message, name="work.txt"):
        (checkout / name).write_text(f"{message}\n")
        git("add", "-A", cwd=checkout)
        git("commit", "-q", "-m", message, cwd=checkout)
        return git("rev-parse", "HEAD", cwd=checkout)

    def task(self, task="1", repo="repo", branch="feat/x", *args):
        """The task worktree of task on branch in repo, holding a commit."""
        folder = branch.replace("/", "-")
        if not (self.ws / folder / repo).exists():
            self.epc("worktree", "add", branch, "--repo", repo)
        self.epc("worktree", "add", "--task", task, branch, "--repo", repo, *args)
        checkout = self.ws / ".tasks" / folder / task / repo
        self.commit(checkout, f"wip {task}", name=f"{task}.txt")
        return checkout

    def landed(self, repo="repo"):
        return git("rev-parse", "refs/heads/feat/x", cwd=self.ws / "main" / repo)[:12]

    def test_epc_worktree_add_task_sets_the_tasks_line_on_the_feature_issue_to_in_progress_with_the_task_branch(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        run = self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)")
        self.assertIn("owner/repo#18 task 1: In progress (`task/feat/x/1`)", run.stdout)

    def test_epc_worktree_add_task_refuses_a_feature_with_no_issue_and_makes_no_worktree(self):
        self.workspace("repo")
        self.host.issue(REPO, 18, "alice", title="`feat/other`: another")
        self.epc("worktree", "add", "feat/x")
        run = self.epc("worktree", "add", "--task", "1", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn('feat/x has no feature issue; open one titled "`feat/x`: <summary>"', run.stderr)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_worktree_add_task_refuses_a_task_with_no_line_and_names_title(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        run = self.epc("worktree", "add", "--task", "2", "feat/x", ok=False)
        self.assertIn("owner/repo#18 lists no task 2 under ## Tasks; add its line, or pass --title <title>",
                      run.stderr)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_worktree_add_task_title_appends_the_tasks_line(self):
        self.workspace("repo")
        self.feature_issue(body="## Tasks\n\n- [ ] 1 First: Planned\n\n## Decisions\n\nSome.")
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "2", "feat/x", "--title", "Fix the first")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: Planned\n"
                                      "- [ ] 2 Fix the first: In progress (`task/feat/x/2`)\n\n## Decisions\n\nSome.")

    def test_epc_worktree_add_task_refuses_two_open_issues_titled_for_one_branch(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(repo=LIB, number=4)
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        run = self.epc("worktree", "add", "--task", "1", "feat/x", "--repo", "repo", ok=False)
        self.assertIn("owner/repo#18 and owner/lib#4 are each titled for feat/x; close all but one", run.stderr)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_worktree_add_task_ignores_an_issue_titled_for_the_branch_that_an_author_without_write_access_opened(self):
        self.workspace("repo")
        self.feature_issue(number=17, author="bob")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)")
        self.assertEqual(self.body(f"/repos/{REPO}/issues/17"), "## Tasks\n\n- [ ] 1 First: Planned")

    def test_epc_worktree_squash_and_epc_sync_print_the_refusal_of_two_issues_titled_for_one_branch(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.task()
        self.feature_issue(repo=LIB, number=4)
        line = "owner/repo#18 and owner/lib#4 are each titled for feat/x; close all but one; rerun epc sync"
        run = self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first")
        self.assertIn(f"\n{line}\n", run.stdout)
        self.assertNotIn("went unread", run.stdout)
        run = self.epc("sync", ok=False)
        self.assertIn(f"epc sync: {line}", run.stderr)
        self.assertNotIn("went unread", run.stderr)

    def test_epc_worktree_squash_checks_the_tasks_line_with_the_landed_commit(self):
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] 1 First: {self.landed()}")

    def test_epc_worktree_squash_writes_owner_repo_at_commit_on_an_issue_of_another_repo(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.task(repo="lib")
        self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] 1 First: owner/lib@{self.landed('lib')}")

    def test_epc_worktree_squash_ends_the_line_in_done_with_a_note_where_the_commits_repo_is_private_and_the_issues_public(self):
        self.host.repo(LIB, private=True)
        self.workspace("repo", "lib")
        self.feature_issue()
        self.task(repo="lib")
        run = self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first")
        self.assertEqual(self.body(), "## Tasks\n\n- [x] 1 First: Done")
        self.assertIn(f"owner/lib@{self.landed('lib')} left out of owner/repo#18: a commit of a private repo in a "
                      "public issue", run.stdout)

    def test_epc_worktree_squash_lands_the_task_warns_and_exits_0_when_the_host_fails(self):
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        run = self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first")
        self.assertIn("epc: the feature issue of feat/x went unread: 503", run.stdout)
        self.assertIn("rerun epc sync", run.stdout)
        self.assertEqual(git("log", "-1", "--format=%B", "refs/heads/feat/x", cwd=self.ws / "main" / "repo"),
                         "feat: add the first\n\nTask: 1")
        self.assertFalse((self.ws / ".tasks" / "feat-x" / "1").exists())

    def test_epc_worktree_add_task_adds_the_worktree_and_warns_when_the_host_cannot_be_reached(self):
        self.workspace("repo")
        self.epc("worktree", "add", "feat/x")
        run = self.epc("worktree", "add", "--task", "1", "feat/x", env={"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"})
        self.assertIn("epc: the feature issue of feat/x went unread:", run.stdout)
        self.assertIn("rerun epc sync", run.stdout)
        self.assertTrue((self.ws / ".tasks" / "feat-x" / "1" / "repo" / ".git").exists())

    def test_epc_sync_checks_the_line_of_a_task_landed_while_the_host_failed(self):
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first")
        self.host.down(False)
        self.epc("sync")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] 1 First: {self.landed()}")

    def test_epc_sync_appends_the_line_of_a_landed_task_the_issue_lacks(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "fix(app): mend the first\n\nTask: 2")
        run = self.epc("sync")
        self.assertEqual(self.body(), f"## Tasks\n\n- [ ] 1 First: Planned\n- [x] 2 mend the first: {self.landed()}")
        self.assertIn(f"owner/repo#18 task 2: {self.landed()}", run.stdout)

    def test_epc_sync_sets_an_open_task_folders_planned_line_in_progress(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.host.down()
        self.epc("worktree", "add", "--task", "1", "feat/x")
        self.host.down(False)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: Planned")
        self.epc("sync")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)")

    def test_epc_sync_keeps_an_in_progress_line_that_has_no_task_folder_and_no_landing(self):
        self.workspace("repo")
        lines = "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)\n- [ ] 2 Second: Planned"
        self.feature_issue(body=lines)
        self.epc("worktree", "add", "feat/x")
        self.epc("sync")
        self.assertEqual(self.body(), lines)
        self.assertEqual(self.host.writes, [])

    def based(self, base_line):
        """feat/y on feat/x, feat/x holding a commit of task 9 pushed to origin, feat/y a commit
        of task 2; the issue of feat/y names its base by base_line."""
        self.workspace("repo")
        self.feature_issue(number=17)
        self.feature_issue(body=f"- {base_line}\n\n## Tasks\n\n- [ ] 2 Second: Planned", branch="feat/y")
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: base work\n\nTask: 9", name="base.txt")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")
        self.epc("worktree", "add", "feat/y", "--base", "feat/x")
        return self.commit(self.ws / "feat-y" / "repo", "feat: second\n\nTask: 2")[:12]

    def drop_feature(self, branch):
        """Removes the worktree and local branch of branch, as a merged feature's removal does."""
        primary = self.ws / "main" / "repo"
        git("worktree", "remove", str(self.ws / branch.replace("/", "-") / "repo"), cwd=primary)
        git("branch", "-q", "-D", branch, cwd=primary)

    def test_epc_sync_reads_the_trailers_from_origins_base_where_the_workspace_holds_no_local_base_branch(self):
        commit = self.based("Base: `feat/x`")
        self.drop_feature("feat/x")
        self.epc("sync")
        self.assertEqual(self.body(), f"- Base: `feat/x`\n\n## Tasks\n\n- [x] 2 Second: {commit}")

    def test_epc_sync_reads_a_features_task_lines_after_its_base_feature_merged_and_its_branch_is_gone(self):
        commit = self.based("Base: #17")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat-x" / "repo")
        self.drop_feature("feat/x")
        self.host.answers[f"/repos/{REPO}/issues/17"]["state"] = "closed"
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #17", merged=True)
        self.epc("sync")
        self.assertEqual(self.body(), f"- Base: #17\n\n## Tasks\n\n- [x] 2 Second: {commit}")

    def test_a_base_line_naming_a_branch_takes_its_open_feature_issue_over_a_merged_pr_of_an_earlier_feature(self):
        commit = self.based("Base: `feat/x`")
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Feature: #5", merged=True)
        self.epc("sync")
        self.assertEqual(self.body(), f"- Base: `feat/x`\n\n## Tasks\n\n- [x] 2 Second: {commit}")

    def test_epc_worktree_squash_leaves_the_line_to_epc_sync_when_its_push_fails(self):
        self.workspace("repo")
        self.feature_issue()
        self.task()
        git("remote", "set-url", "origin", str(self.ws / "gone.git"), cwd=self.ws / "main" / "repo")
        run = self.epc("worktree", "squash", "1", "feat/x", "-m", "feat: add the first", ok=False)
        self.assertIn("epc: task 1's line waits for the push of feat/x; push it, then run epc sync", run.stdout)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)")

    def test_a_base_line_naming_a_branch_gives_the_base_as_one_naming_an_issue_does(self):
        commit = self.based("Base: #17")
        self.epc("sync")
        self.assertEqual(self.body(), f"- Base: #17\n\n## Tasks\n\n- [x] 2 Second: {commit}")
        self.host.answers[ISSUE]["body"] = "- Base: `feat/x`\n\n## Tasks\n\n- [ ] 2 Second: Planned"
        self.epc("sync")
        self.assertEqual(self.body(), f"- Base: `feat/x`\n\n## Tasks\n\n- [x] 2 Second: {commit}")


if __name__ == "__main__":
    unittest.main()
