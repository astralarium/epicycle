"""The feature issue's task lines, base and PRs (lib/epicycle/tracking.py) as epc worktree add,
epc worktree squash and epc sync keep them, against a stub GitHub API on 127.0.0.1."""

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
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
sys.path.insert(0, str(HERE))
from hoststub import HostStub  # noqa: E402

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import tracking  # noqa: E402

REPO, LIB = "owner/repo", "owner/lib"
ISSUE = f"/repos/{REPO}/issues/18"
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "GH_"))}
ENV.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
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


class HostCase(unittest.TestCase):
    """A workspace of repos whose origins the stub host serves."""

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


class TrackingTest(HostCase):
    def test_epc_worktree_add_task_sets_the_tasks_line_on_the_feature_issue_to_in_progress_with_the_task_branch(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        run = self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)")
        self.assertIn("owner/repo#18 task 1: In progress (`task/feat/x/1`)", run.stdout)

    def test_epc_worktree_add_refuses_a_second_task_on_a_branch_without_a_feature_issue_naming_the_issue_to_open(self):
        self.workspace("repo")
        self.host.issue(REPO, 18, "alice", title="`feat/other`: another")
        self.epc("worktree", "add", "feat/x")
        run = self.epc("worktree", "add", "--task", "2", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn('feat/x is a change, one task without a feature issue; task 2 needs the issue: open one titled '
                      '"`feat/x`: <summary>"', run.stderr)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_worktree_add_task_1_on_a_branch_without_a_feature_issue_adds_the_worktree_and_writes_no_issue(self):
        self.workspace("repo")
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertTrue((self.ws / ".tasks" / "feat-x" / "1" / "repo" / ".git").exists())
        self.assertEqual(self.host.writes, [])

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
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        self.feature_issue(repo=LIB, number=4)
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
        self.assertIn(f"owner/repo#18: owner/lib@{self.landed('lib')} left out: a commit of a private repo in a "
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

    def test_epc_sync_keeps_the_line_of_a_task_whose_trailer_came_in_with_a_merged_branch(self):
        self.workspace("repo")
        self.feature_issue(body="## Tasks\n\n- [ ] 1 First: Planned\n- [ ] 2 Second: Planned")
        self.epc("worktree", "add", "feat/x")
        primary, checkout = self.ws / "main" / "repo", self.ws / "feat-x" / "repo"
        git("branch", "feat/other", "main", cwd=primary)
        git("worktree", "add", "-q", str(self.ws / "other"), "feat/other", cwd=primary)
        self.commit(self.ws / "other", "feat: another feature's task\n\nTask: 2", name="other.txt")
        self.commit(checkout, "feat: add the first\n\nTask: 1")
        git("merge", "-q", "--no-ff", "-m", "Merge branch 'feat/other' into feat/x", "feat/other", cwd=checkout)
        first = git("rev-parse", "HEAD^1", cwd=checkout)[:12]
        self.epc("sync")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] 1 First: {first}\n- [ ] 2 Second: Planned")

    def test_a_feature_issue_the_tokens_own_login_opened_counts_without_write_access(self):
        self.host.login = "carol"
        self.workspace("repo")
        self.feature_issue(author="carol")
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: In progress (`task/feat/x/1`)")


class BaseLineTest(unittest.TestCase):
    def test_a_base_line_follows_the_list_opening_the_body(self):
        self.assertEqual(tracking.with_line("- Epic: #33\n\n## Tasks", tracking.BASE_LINE, "- Base: #17"),
                         "- Epic: #33\n- Base: #17\n\n## Tasks")

    def test_a_base_line_opens_a_body_without_a_list(self):
        self.assertEqual(tracking.with_line("## Tasks\n", tracking.BASE_LINE, "- Base: `feat/x`"),
                         "- Base: `feat/x`\n\n## Tasks")

    def test_a_body_holding_a_base_line_stays(self):
        self.assertEqual(tracking.with_line("## Tasks\n\n- Base: #3", tracking.BASE_LINE, "- Base: #17"),
                         "## Tasks\n\n- Base: #3")


class FeaturePullTest(HostCase):
    def pulls(self, repo=REPO):
        """{number: pulls entry} of repo's PRs."""
        return dict(self.host.pulls.get(repo, {}))

    def made(self, repo=REPO):
        """The one PR epc made in repo."""
        posted = [path for path, _ in self.host.writes if path == f"/repos/{repo}/pulls"]
        self.assertEqual(len(posted), 1, self.host.writes)
        return max(self.host.pulls[repo].values(), key=lambda entry: entry["number"])

    def land(self, task="1", repo="repo", ok=True):
        self.task(task, repo)
        return self.epc("worktree", "squash", task, "feat/x", "-m", f"feat: add task {task}", ok=ok)

    def epic(self, *repos):
        """Epic owner/repo#33 holding #18 as its sub-issue; each repo's milestone names it, the
        feature issue in owner/repo's."""
        self.host.issue(REPO, 33, "alice", title="An epic", body="## Aim\n\nAn aim.")
        self.host.sub_issues(REPO, 33, (REPO, 18))
        for number, repo in enumerate(repos, 1):
            self.host.milestone(repo, number, f"{repo} 01", "Epic: owner/repo#33")
        self.host.issue(REPO, 18, "alice", title="`feat/x`: a feature", body="## Tasks\n\n- [ ] 1 First: Planned",
                        milestone="owner/repo 01")

    def test_epc_worktree_squash_opens_the_features_draft_pr_after_its_push_its_body_the_feature_line_and_needs_attention_alone(self):
        self.workspace("repo")
        self.feature_issue()
        run = self.land()
        pull = self.made()
        self.assertEqual(pull["body"], "- Feature: #18\n\n## Needs attention\n\nNothing: agents are working.")
        self.assertTrue(pull["draft"])
        self.assertEqual(pull["head"]["ref"], "feat/x")
        self.assertIn("owner/repo#19 opened: draft PR of feat/x into main", run.stdout)
        self.assertLess(run.stdout.index("push -q -u origin feat/x"), run.stdout.index("owner/repo#19 opened"))

    def test_the_prs_title_is_the_branchs_type_and_the_issues_summary(self):
        self.workspace("repo")
        self.host.issue(REPO, 18, "alice", title="`fix/x`: mend the parser", body="## Tasks\n\n- [ ] 1 First: Planned")
        self.epc("worktree", "add", "fix/x")
        self.epc("worktree", "add", "--task", "1", "fix/x")
        self.commit(self.ws / ".tasks" / "fix-x" / "1" / "repo", "wip")
        self.epc("worktree", "squash", "1", "fix/x", "-m", "fix: mend it")
        self.assertEqual(self.host.pulls[REPO][19]["title"], "fix: mend the parser")

    def test_the_prs_base_is_the_branch_of_the_issue_the_feature_issues_base_line_names_with_no_base_in_the_branchs_local_config(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] 1 First: Planned")
        self.epc("worktree", "add", "feat/w")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat-w" / "repo")
        self.epc("worktree", "add", "feat/x")
        git("config", "--unset", "branch.feat/x.epicycleBase", cwd=self.ws / "main" / "repo")
        self.land()
        self.assertEqual(self.made()["base"]["ref"], "feat/w")

    def test_the_prs_milestone_is_the_one_of_its_repo_that_names_the_issues_epic(self):
        self.workspace("repo", "lib")
        self.host.milestone(LIB, 7, "lib 00", "Epic: owner/repo#30")
        self.epic(REPO, LIB)
        self.epc("worktree", "add", "feat/x", "--repo", "repo,lib")
        self.land(repo="lib")
        self.assertEqual(self.made(LIB)["milestone"]["title"], "owner/lib 01")

    def test_a_one_task_features_pr_links_its_issue(self):
        self.workspace("repo")
        self.feature_issue()
        self.land()
        body = self.made()["body"]
        self.assertEqual(body.split("\n")[0], "- Feature: #18")
        self.assertIsNone(re.search(r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\b", body))

    def test_a_feature_in_two_repos_gets_a_pr_in_each_the_pr_outside_the_issues_repo_links_the_issue_in_full_form(self):
        self.workspace("repo", "lib")
        self.feature_issue(body="## Tasks\n\n- [ ] 1 First: Planned\n- [ ] 2 Second: Planned")
        self.epc("worktree", "add", "feat/x", "--repo", "repo,lib")
        self.land("1", "repo")
        self.land("2", "lib")
        self.assertEqual(self.made()["body"].split("\n")[0], "- Feature: #18")
        self.assertEqual(self.made(LIB)["body"].split("\n")[0], "- Feature: owner/repo#18")

    def test_epc_worktree_squash_leaves_a_pr_that_belongs_to_the_feature_as_it_is_a_closed_one_included(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "alice", head="feat/x", body="- Feature: #18", state="closed")
        self.land()
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual([path for path, _ in self.host.writes if "/pulls" in path or path.endswith("/30")], [])

    def test_epc_worktree_squash_writes_the_feature_line_into_a_pr_opened_by_hand_for_the_branch_and_makes_no_second(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "alice", head="feat/x", body="By hand.")
        run = self.land()
        self.epc("sync")
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual(self.host.pulls[REPO][30]["body"], "- Feature: #18\n\nBy hand.")
        self.assertIn("owner/repo#30 Feature: #18", run.stdout)
        self.assertEqual([path for path, _ in self.host.writes if "/pulls" in path or path.endswith("/30")],
                         [f"/repos/{REPO}/issues/30"])

    def test_an_open_pr_of_the_branch_into_its_base_by_an_author_without_write_access_is_named_with_its_fix_and_no_pr_is_made(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "bob", head="feat/x")
        run = self.land()
        self.assertIn("owner/repo#30 pr open bob: opened by an author without write access; close it to let epc "
                      "open the feature's PR", run.stdout)
        self.assertNotIn("went unmade", run.stdout)
        self.assertEqual([path for path, _ in self.host.writes if path == f"/repos/{REPO}/pulls"], [])

    def test_a_merged_pr_of_an_earlier_feature_on_the_same_branch_name_stops_no_new_pr(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Feature: #5", merged=True)
        self.land()
        self.assertEqual(self.made()["number"], 19)

    def test_epc_worktree_add_without_base_takes_the_base_of_the_feature_issues_base_line(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] 1 First: Planned")
        self.epc("worktree", "add", "feat/w")
        tip = self.commit(self.ws / "feat-w" / "repo", "feat: base work")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat-w" / "repo")
        self.epc("worktree", "add", "feat/x")
        primary = self.ws / "main" / "repo"
        self.assertEqual(git("config", "branch.feat/x.epicycleBase", cwd=primary), "feat/w")
        self.assertEqual(git("rev-parse", "refs/heads/feat/x", cwd=primary), tip)

    def test_epc_worktree_add_base_writes_the_base_line_into_an_issue_that_has_none(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue()
        self.epc("worktree", "add", "feat/w")
        run = self.epc("worktree", "add", "feat/x", "--base", "feat/w")
        self.assertEqual(self.body(), "- Base: #17\n\n## Tasks\n\n- [ ] 1 First: Planned")
        self.assertIn("owner/repo#18 Base: #17", run.stdout)

    def test_epc_worktree_add_base_writes_the_branch_into_a_public_issue_whose_base_issue_is_private_with_a_note(self):
        self.host.repo(LIB, private=True)
        self.workspace("repo", "lib")
        self.feature_issue(repo=LIB, number=4, branch="feat/w")
        self.feature_issue()
        self.epc("worktree", "add", "feat/w", "--repo", "repo")
        run = self.epc("worktree", "add", "feat/x", "--base", "feat/w", "--repo", "repo")
        self.assertEqual(self.body(), "- Base: `feat/w`\n\n## Tasks\n\n- [ ] 1 First: Planned")
        self.assertIn("owner/lib#4 left out of owner/repo#18: an issue of a private repo in a public issue", run.stdout)
        self.assertIn("owner/repo#18 Base: `feat/w`", run.stdout)

    def test_epc_worktree_add_base_refuses_a_base_that_differs_from_the_issues_line(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] 1 First: Planned")
        self.epc("worktree", "add", "feat/w")
        run = self.epc("worktree", "add", "feat/x", "--base", "main", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("the base of owner/repo#18 is feat/w; pass --base feat/w", run.stderr)
        self.assertFalse((self.ws / "feat-x").exists())

    def test_epc_worktree_add_keeps_a_held_base_where_the_feature_issue_holds_no_base_line(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue()
        self.epc("worktree", "add", "feat/w")
        primary = self.ws / "main" / "repo"
        git("branch", "-q", "feat/x", "feat/w", cwd=primary)
        git("config", "branch.feat/x.epicycleBase", "feat/w", cwd=primary)
        self.epc("worktree", "add", "feat/x")
        self.assertEqual(git("config", "branch.feat/x.epicycleBase", cwd=primary), "feat/w")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] 1 First: Planned")

    def test_epc_worktree_add_refuses_two_open_issues_titled_for_the_branch_and_makes_no_worktree(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(repo=LIB, number=4)
        run = self.epc("worktree", "add", "feat/x", "--repo", "repo", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("owner/repo#18 and owner/lib#4 are each titled for feat/x; close all but one", run.stderr)
        self.assertFalse((self.ws / "feat-x").exists())

    def test_epc_worktree_add_refuses_a_base_line_naming_no_feature_issue_and_makes_no_worktree(self):
        self.workspace("repo")
        self.host.issue(REPO, 17, "alice", title="A plain issue")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] 1 First: Planned")
        run = self.epc("worktree", "add", "feat/x", ok=False)
        self.assertIn("the Base line of owner/repo#18 names owner/repo#17, no feature issue", run.stderr)
        self.assertFalse((self.ws / "feat-x").exists())

    def test_a_pr_whose_milestone_fails_to_set_stays_opened_and_names_the_milestone_to_set(self):
        self.workspace("repo")
        self.epic(REPO)
        self.host.refuse(f"/repos/{REPO}/issues/34")
        run = self.land()
        self.assertIn("owner/repo#34 opened: draft PR of feat/x into main", run.stdout)
        self.assertIn("owner/repo#34: its milestone went unset: 500", run.stdout)
        self.assertIn("; set it to owner/repo 01", run.stdout)
        self.assertNotIn("went unmade", run.stdout)
        self.assertIn("owner/repo#33 refreshed", run.stdout)
        self.assertIn("   - #34", self.body(f"/repos/{REPO}/issues/33"))

    def test_a_held_base_with_no_base_line_gives_the_pr_that_base_and_epc_sync_reads_the_task_lines_over_that_range(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.epc("worktree", "add", "feat/w")
        self.commit(self.ws / "feat-w" / "repo", "feat: base work\n\nTask: 9", name="base.txt")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat-w" / "repo")
        self.epc("worktree", "add", "feat/x", "--base", "feat/w")
        self.feature_issue()
        self.land()
        self.assertEqual(self.made()["base"]["ref"], "feat/w")
        self.epc("sync")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] 1 First: {self.landed()}")

    def test_a_held_base_whose_feature_merged_and_whose_branch_is_gone_gives_way_to_that_features_base(self):
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.epc("worktree", "add", "feat/w")
        self.commit(self.ws / "feat-w" / "repo", "feat: base work\n\nTask: 9", name="base.txt")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat-w" / "repo")
        self.epc("worktree", "add", "feat/x", "--base", "feat/w")
        self.feature_issue()
        commit = self.commit(self.ws / "feat-x" / "repo", "feat: first\n\nTask: 1")[:12]
        git("push", "-q", "origin", "feat/w:main", ":feat/w", cwd=self.ws / "feat-w" / "repo")
        self.drop_feature("feat/w")
        self.host.answers[f"/repos/{REPO}/issues/17"]["state"] = "closed"
        self.host.pull(REPO, 40, "alice", head="feat/w", body="- Feature: #17", merged=True)
        self.epc("sync")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] 1 First: {commit}")

    def test_a_forks_pr_from_a_branch_of_the_same_name_stops_no_new_pr(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "bob", head="feat/x", head_repo="bob/repo")
        self.land()
        self.assertEqual(self.made()["number"], 31)
        self.assertEqual(self.made()["head"]["repo"]["full_name"], REPO)

    def chained(self, base, w_state="closed", w_pull=(), draft_w=False, v_author="alice", v_pull=()):
        """feat/x on base, pushed, holding a commit, its issue's Base line naming #17 of feat/w, in
        w_state, merged through PR 21 with a Feature line, of w_pull's fields, its body included,
        beside an open draft PR 22 of feat/w where draft_w; #17's Base line naming #16 of feat/v,
        merged through PR 20 by v_author with no Feature line, of v_pull's fields; origin holding
        base."""
        self.workspace("repo")
        if base != "main":
            git("push", "-q", "origin", f"main:{base}", cwd=self.ws / "main" / "repo")
        self.host.issue(REPO, 16, "alice", title="`feat/v`: an old fix", state="closed")
        self.host.issue(REPO, 17, "alice", title="`feat/w`: a base", body="- Base: #16", state=w_state)
        self.host.pull(REPO, 20, v_author, head="feat/v", merged=True, created="2026-01-03T00:00:00Z",
                       **dict(v_pull))
        self.host.pull(REPO, 21, "alice", head="feat/w", merged=True, **{"body": "- Feature: #17", **dict(w_pull)})
        if draft_w:
            self.host.pull(REPO, 22, "alice", head="feat/w", body="- Feature: #17", draft=True)
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] 1 First: Planned")
        self.epc("worktree", "add", "feat/x", "--base", base)
        self.commit(self.ws / "feat-x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")

    def test_epc_sync_resolves_a_features_base_to_the_default_branch_when_its_bases_base_merged_through_a_pr_with_no_feature_line(self):
        self.chained("main")
        self.epc("sync")
        self.assertEqual(self.made()["base"]["ref"], "main")

    def test_a_merged_pr_from_a_forks_branch_of_the_same_name_does_not_count_as_the_bases_merge(self):
        self.chained("feat/v", v_pull={"head_repo": "owner/repo-fork"})
        self.epc("sync")
        self.assertEqual(self.made()["base"]["ref"], "feat/v")

    def test_a_base_whose_pr_with_no_feature_line_merged_into_a_side_branch_stays_the_base(self):
        self.chained("feat/w", w_state="open", w_pull={"base": "side", "body": ""})
        self.epc("sync")
        self.assertEqual(self.made()["base"]["ref"], "feat/w")

    def test_a_base_holding_a_trusted_open_pr_beside_its_merged_one_stays_the_base(self):
        self.chained("feat/w", w_state="open", draft_w=True)
        self.epc("sync")
        self.assertEqual(self.made()["base"]["ref"], "feat/w")

    def test_an_untrusted_authors_merged_pr_whose_feature_line_names_the_bases_issue_counts_as_the_bases_merge(self):
        self.chained("main", v_author="mallory", v_pull={"body": "- Feature: #16"})
        self.epc("sync")
        self.assertEqual(self.made()["base"]["ref"], "main")

    def test_a_pr_in_a_public_repo_for_an_issue_in_a_private_one_holds_no_feature_line_with_a_note_and_a_later_landing_makes_no_second_pr(self):
        self.host.repo(REPO, private=True)
        self.workspace("repo", "lib")
        self.feature_issue(body="## Tasks\n\n- [ ] 1 First: Planned\n- [ ] 2 Second: Planned")
        self.epc("worktree", "add", "feat/x", "--repo", "repo,lib")
        run = self.land("1", "lib")
        pull = self.made(LIB)
        self.assertEqual(pull["body"], "## Needs attention\n\nNothing: agents are working.")
        self.assertIn(f"owner/repo#18 left out of owner/lib#{pull['number']}: an issue of a private repo in a public PR",
                      run.stdout)
        self.land("2", "lib")
        self.made(LIB)

    def test_epc_worktree_squash_lands_the_task_and_exits_0_when_the_prs_creation_fails_the_next_landing_opens_it(self):
        self.workspace("repo")
        self.feature_issue(body="## Tasks\n\n- [ ] 1 First: Planned\n- [ ] 2 Second: Planned")
        self.host.refuse(f"/repos/{REPO}/pulls")
        run = self.land("1")
        self.assertIn("epc: the PR of feat/x in owner/repo went unmade: 500", run.stdout)
        self.assertIn(f"- [x] 1 First: {self.landed()}", self.body())
        self.assertEqual(self.pulls(), {})
        self.host.refuse(f"/repos/{REPO}/pulls", None)
        self.host.writes.clear()
        self.land("2")
        self.made()

    def test_epc_worktree_squash_lands_the_first_task_of_a_branch_without_a_feature_issue_and_opens_its_pr(self):
        self.workspace("repo")
        run = self.land()
        self.assertEqual(git("log", "-1", "--format=%B", "refs/heads/feat/x", cwd=self.ws / "main" / "repo"),
                         "feat: add task 1\n\nTask: 1")
        pull = self.made()
        self.assertEqual(pull["title"], "feat: add task 1")
        self.assertEqual(pull["body"], "## Needs attention\n\nNothing: agents are working.")
        self.assertEqual((pull["head"]["ref"], pull["base"]["ref"]), ("feat/x", "main"))
        self.assertIn("owner/repo#1 opened: draft PR of feat/x into main", run.stdout)
        self.assertNotIn("feature issue", run.stdout)
        self.assertEqual([path for path, _ in self.host.writes if "/issues" in path], [])

    def test_epc_worktree_squash_of_a_change_leaves_its_open_pr_as_it_is_and_makes_no_second(self):
        self.workspace("repo")
        self.host.pull(REPO, 30, "alice", head="feat/x", body="- Epic: #33")
        self.land()
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual(self.host.writes, [])

    def test_epc_sync_names_no_missing_feature_issue_for_a_branch_of_one_task(self):
        self.workspace("repo")
        self.task()
        self.host.down()
        self.epc("worktree", "squash", "1", "feat/x", "-m", "fix: mend the parser")
        self.host.down(False)
        run = self.epc("sync")
        self.assertNotIn("feature issue", run.stdout + run.stderr)
        self.assertEqual(self.made()["title"], "feat: mend the parser")
        self.epc("sync")
        self.made()

    def pushed_change(self):
        """feat/x without a feature issue, holding task 1's landing pushed to origin; its head."""
        self.workspace("repo")
        self.epc("worktree", "add", "feat/x")
        head = self.commit(self.ws / "feat-x" / "repo", "feat: first\n\nTask: 1")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")
        return head

    def test_epc_sync_leaves_a_closed_change_pr_alone_and_opens_no_second(self):
        head = self.pushed_change()
        self.host.pull(REPO, 30, "alice", head="feat/x", state="closed", sha=head)
        self.epc("sync")
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual([path for path, _ in self.host.writes if "/pulls" in path], [])

    def test_epc_sync_leaves_a_merged_change_pr_alone_and_opens_no_second(self):
        head = self.pushed_change()
        self.host.pull(REPO, 30, "alice", head="feat/x", merged=True, sha=head)
        self.epc("sync")
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual([path for path, _ in self.host.writes if "/pulls" in path], [])

    def test_epc_sync_opens_a_new_pr_for_a_change_on_a_reused_branch_whose_earlier_pr_merged(self):
        self.pushed_change()
        self.host.pull(REPO, 30, "alice", head="feat/x", merged=True)
        run = self.epc("sync")
        self.assertEqual(list(self.pulls()), [30, 31])
        self.assertEqual(self.made()["title"], "feat: first")
        self.assertIn("owner/repo#31 opened: draft PR of feat/x into main", run.stdout)

    def test_a_changes_pr_gains_its_feature_line_once_its_issue_opens_and_the_issue_closes_once_it_merged(self):
        head = self.pushed_change()
        self.host.pull(REPO, 30, "alice", head="feat/x", sha=head, body="- Epic: #33\n\n## Needs attention")
        self.feature_issue(body="## Tasks\n\n- [ ] 2 Second: Planned")
        run = self.epc("sync")
        self.assertEqual(self.host.pulls[REPO][30]["body"], "- Epic: #33\n- Feature: #18\n\n## Needs attention")
        self.assertIn("owner/repo#30 Feature: #18", run.stdout)
        self.assertEqual(self.host.answers[ISSUE]["state"], "open")
        self.host.pull(REPO, 30, "alice", head="feat/x", sha=head, merged=True, body=self.host.pulls[REPO][30]["body"])
        run = self.epc("sync")
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual(self.host.answers[ISSUE]["state"], "closed")
        self.assertIn("owner/repo#18 closed: its PRs merged", run.stdout)

    def test_epc_sync_names_the_missing_feature_issue_of_a_pushed_branch_without_one_holding_no_task_and_opens_no_pr(self):
        self.workspace("repo")
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")
        run = self.epc("sync")
        self.assertIn('epc: feat/x has no feature issue; open one titled "`feat/x`: <summary>" to track its tasks',
                      run.stdout)
        self.assertEqual(self.pulls(), {})

    def test_a_closed_changes_pr_gains_no_feature_line_and_the_next_landing_opens_the_features_pr(self):
        head = self.pushed_change()
        self.host.pull(REPO, 30, "alice", head="feat/x", state="closed", sha=head, body="A change.")
        self.feature_issue(body="## Tasks\n\n- [ ] 2 Second: Planned")
        self.epc("sync")
        self.assertEqual(self.host.pulls[REPO][30]["body"], "A change.")
        self.assertEqual(list(self.pulls()), [30])
        self.land("2")
        self.assertEqual(self.made()["body"], "- Feature: #18\n\n## Needs attention\n\nNothing: agents are working.")

    def test_a_merged_changes_pr_gains_no_feature_line_of_an_issue_opened_later_and_the_issue_stays_open(self):
        head = self.pushed_change()
        self.host.pull(REPO, 30, "alice", head="feat/x", merged=True, sha=head, body="A change.")
        self.feature_issue(body="## Tasks\n\n- [ ] 2 Second: Planned")
        self.epc("sync")
        self.assertEqual(self.host.pulls[REPO][30]["body"], "A change.")
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual(self.host.answers[ISSUE]["state"], "open")

    def test_a_closed_changes_pr_in_a_public_repo_for_a_private_issue_counts_as_the_changes_pr(self):
        self.host.repo(REPO, private=True)
        self.workspace("repo", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "lib")
        head = self.commit(self.ws / "feat-x" / "lib", "feat: first\n\nTask: 1")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "lib")
        self.host.pull(LIB, 30, "alice", head="feat/x", state="closed", sha=head, body="A change.")
        self.feature_issue(body="## Tasks\n\n- [ ] 2 Second: Planned")
        self.epc("sync")
        self.assertEqual(list(self.pulls(LIB)), [30])
        self.assertEqual(self.host.pulls[LIB][30]["body"], "A change.")

    def test_a_feature_issue_in_a_private_repo_closes_once_the_open_change_pr_in_a_public_repo_that_predates_it_merges(self):
        self.host.repo(REPO, private=True)
        self.workspace("repo", "lib")
        self.epc("worktree", "add", "feat/x", "--repo", "lib")
        head = self.commit(self.ws / "feat-x" / "lib", "feat: first\n\nTask: 1")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "lib")
        made = "2025-12-01T00:00:00Z"
        self.host.pull(LIB, 30, "alice", head="feat/x", sha=head, body="A change.", created=made)
        self.feature_issue(body="## Tasks\n\n- [ ] 2 Second: Planned")
        run = self.epc("sync")
        self.assertEqual(self.host.pulls[LIB][30]["body"], "A change.")
        self.assertTrue(self.body().startswith("- Change: owner/lib#30\n\n## Tasks"), self.body())
        self.assertIn("owner/repo#18 Change: owner/lib#30", run.stdout)
        self.assertEqual(self.host.answers[ISSUE]["state"], "open")
        self.host.pull(LIB, 30, "alice", head="feat/x", sha=head, merged=True, body="A change.", created=made)
        run = self.epc("sync")
        self.assertEqual(self.host.answers[ISSUE]["state"], "closed")
        self.assertIn("owner/repo#18 closed: its PRs merged", run.stdout)

    def test_epc_sync_after_a_change_merges_names_no_issue_to_open_for_it(self):
        head = self.pushed_change()
        git("push", "-q", "origin", "feat/x:main", cwd=self.ws / "feat-x" / "repo")
        self.host.pull(REPO, 30, "alice", head="feat/x", merged=True, sha=head)
        run = self.epc("sync")
        self.assertNotIn("feature issue", run.stdout + run.stderr)
        self.assertFalse((self.ws / "feat-x").exists(), run.stdout)

    def test_epc_worktree_add_task_1_on_a_change_whose_task_1_landed_is_refused(self):
        self.workspace("repo")
        self.land()
        run = self.epc("worktree", "add", "--task", "1", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn('feat/x is a change whose task 1 landed; its next task needs the feature issue: open one '
                      'titled "`feat/x`: <summary>"', run.stderr)
        self.assertFalse((self.ws / ".tasks" / "feat-x" / "1").exists())

    def test_epc_worktree_add_task_1_in_another_repo_of_a_change_whose_task_1_landed_is_refused(self):
        self.workspace("repo", "lib")
        self.land(repo="lib")
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        run = self.epc("worktree", "add", "--task", "1", "feat/x", "--repo", "repo", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("feat/x is a change whose task 1 landed", run.stderr)
        self.assertFalse((self.ws / ".tasks" / "feat-x" / "1").exists())

    def test_epc_sync_opens_a_features_pr_in_a_repo_whose_base_reads_beside_one_whose_base_is_unreadable(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x", "--repo", "repo,lib")
        for name in ("repo", "lib"):
            self.commit(self.ws / "feat-x" / name, "feat: work\n\nTask: 1")
            git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / name)
        git("config", "branch.feat/x.epicycleBase", "feat/gone", cwd=self.ws / "main" / "lib")
        run = self.epc("sync", ok=False)
        self.assertEqual(self.made()["head"]["ref"], "feat/x")
        self.assertEqual(self.pulls(LIB), {})
        self.assertIn("owner/repo#18: its landed task lines went unwritten", run.stdout + run.stderr)
        self.assertIn("the PR of feat/x in owner/lib went unmade", run.stdout + run.stderr)

    def test_epc_worktree_squash_h_names_a_change_taking_task_1_alone(self):
        run = self.epc("worktree", "squash", "-h")
        self.assertIn("a change, a branch without an issue, takes task 1 alone.", " ".join(run.stdout.split()))

    def test_epc_sync_names_the_missing_feature_issue_of_a_branch_without_one_holding_two_tasks(self):
        self.workspace("repo")
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: first\n\nTask: 1", name="1.txt")
        self.commit(self.ws / "feat-x" / "repo", "feat: second\n\nTask: 2", name="2.txt")
        run = self.epc("sync")
        self.assertIn('epc: feat/x has no feature issue; open one titled "`feat/x`: <summary>" to track its tasks',
                      run.stdout)

    def test_epc_sync_opens_the_pr_of_a_pushed_feature_branch_that_has_none(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")
        run = self.epc("sync")
        self.assertEqual(self.made()["body"], "- Feature: #18\n\n## Needs attention\n\nNothing: agents are working.")
        self.assertIn("owner/repo#19 opened: draft PR of feat/x into main", run.stdout)
        self.epc("sync")
        self.made()

    def test_epc_sync_opens_no_pr_of_a_pushed_feature_branch_holding_nothing_ahead_of_its_base(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")
        self.epc("sync")
        self.assertEqual(self.pulls(), {})

    def test_where_the_host_refuses_drafts_the_pr_is_ready_and_its_title_opens_with_draft(self):
        self.host.no_drafts.add(REPO)
        self.workspace("repo")
        self.feature_issue()
        run = self.land()
        pull = self.host.pulls[REPO][19]
        self.assertFalse(pull["draft"])
        self.assertEqual(pull["title"], "Draft: feat: a feature")
        self.assertIn("owner/repo#19 opened: draft PR of feat/x into main", run.stdout)

    def test_a_new_pr_appears_in_its_epics_features(self):
        self.workspace("repo")
        self.epic(REPO)
        run = self.land()
        self.assertEqual(self.body(f"/repos/{REPO}/issues/33"),
                         "## Aim\n\nAn aim.\n\n<!-- epc-lists -->\n## Features\n\n1. #18\n   - #34\n\n"
                         "## Open items\n<!-- epc-lists -->")
        self.assertIn("owner/repo#33 refreshed", run.stdout)
        self.assertEqual(self.made()["milestone"]["title"], "owner/repo 01")

    def test_a_landing_notes_the_refusal_of_an_epic_an_untrusted_author_opened_with_its_one_fix(self):
        self.workspace("repo")
        self.epic(REPO)
        self.host.issue(REPO, 33, "mallory", title="An epic", body="## Aim\n\nAn aim.")
        run = self.land()
        self.assertIn("owner/repo#33 issue open mallory: opened by an author without write access; "
                      "name an issue a writer opened as the epic\n", run.stdout)
        self.assertNotIn("rerun epc sync", run.stdout)
        self.assertEqual(self.body(f"/repos/{REPO}/issues/33"), "## Aim\n\nAn aim.")


class SettleTest(HostCase):
    def base(self, number):
        return self.host.pulls[REPO][number]["base"]["ref"]

    def closed(self, path=ISSUE):
        return any(written == path and data.get("state") == "closed" for written, data in self.host.writes)

    def stacked(self, base_state="merged"):
        """feat/w's merged PR #41 into main, feat/x's PR #40 into feat/w in base_state, feat/y's
        open PR #42 into feat/x; #16 closed and #17 open, the issues of feat/w and feat/x."""
        self.workspace("repo")
        self.host.issue(REPO, 16, "alice", title="`feat/w`: a base", state="closed")
        self.feature_issue(number=17)
        self.host.pull(REPO, 41, "alice", head="feat/w", body="- Feature: #16", merged=True)
        self.host.pull(REPO, 40, "alice", base="feat/w", head="feat/x", body="- Feature: #17",
                       merged=base_state == "merged")
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y", body="- Feature: #18")

    def test_epc_sync_retargets_a_pr_whose_base_pr_merged_to_that_prs_base_in_the_run_that_removes_the_bases_feature_folder(self):
        self.based("Base: #17")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #17", merged=True)
        self.host.pull(REPO, 41, "alice", base="feat/x", head="feat/y", body="- Feature: #18")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat-x" / "repo")
        run = self.epc("sync")
        self.assertEqual(self.base(41), "main")
        self.assertIn("owner/repo#41 retargeted from feat/x to main", run.stdout)
        self.assertFalse((self.ws / "feat-x").exists(), run.stdout)

    def test_epc_sync_retargets_a_pr_whose_base_merged_through_a_pr_with_no_feature_line(self):
        self.workspace("repo")
        self.feature_issue(number=16, branch="feat/w")
        self.feature_issue(number=17, body="- Base: #16")
        self.host.pull(REPO, 41, "alice", head="feat/w", merged=True)
        self.host.pull(REPO, 42, "alice", base="feat/w", head="feat/x", body="- Feature: #17")
        run = self.epc("sync")
        self.assertEqual(self.base(42), "main")
        self.assertIn("owner/repo#42 retargeted from feat/w to main", run.stdout)

    def test_epc_sync_retargets_through_two_merged_bases_rooted_on_a_branch_other_than_the_default(self):
        self.workspace("repo")
        self.host.issue(REPO, 16, "alice", title="`feat/w`: a base", state="closed")
        self.feature_issue(number=17)
        self.host.pull(REPO, 41, "alice", base="develop", head="feat/w", body="- Feature: #16", merged=True)
        self.host.pull(REPO, 40, "alice", base="feat/w", head="feat/x", body="- Feature: #17", merged=True)
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y", body="- Feature: #18")
        self.epc("sync")
        self.assertEqual(self.base(42), "develop")

    def test_epc_sync_retargets_a_pr_whose_base_merged_with_no_feature_line_into_the_branch_its_stated_base_gave_way_to(self):
        self.workspace("repo")
        self.feature_issue(number=15, branch="feat/u")
        self.host.issue(REPO, 16, "alice", title="`feat/v`: a base", body="- Base: #15", state="closed")
        self.feature_issue(number=17, branch="feat/w", body="- Base: #16")
        self.host.pull(REPO, 40, "alice", base="feat/u", head="feat/v", body="- Feature: #16", merged=True)
        self.host.pull(REPO, 41, "alice", base="feat/u", head="feat/w", merged=True)
        self.host.pull(REPO, 42, "alice", base="feat/w", head="feat/x", body="- Feature: #18")
        run = self.epc("sync")
        self.assertEqual(self.base(42), "feat/u")
        self.assertIn("owner/repo#42 retargeted from feat/w to feat/u", run.stdout)

    def test_epc_sync_retargets_a_pr_of_a_repo_without_a_primary_checkout_by_the_hosts_default_branch(self):
        self.host.repo(LIB, default="trunk")
        self.host.permission(LIB, "alice", "write")
        self.workspace("repo", "lib")
        subprocess.run(["rm", "-rf", str(self.ws / "main" / "lib" / ".git")], check=True)
        self.feature_issue(number=16, branch="feat/w")
        self.host.pull(LIB, 5, "alice", base="trunk", head="feat/w", merged=True)
        self.host.pull(LIB, 6, "alice", base="feat/w", head="feat/x", body="- Feature: owner/repo#18")
        run = self.epc("sync", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("holds no checkout of lib", run.stdout + run.stderr)
        self.assertEqual(self.host.pulls[LIB][6]["base"]["ref"], "trunk")
        self.assertIn("owner/lib#6 retargeted from feat/w to trunk", run.stdout)

    def test_epc_sync_retargets_in_a_checkout_that_cannot_read_origins_default_branch(self):
        self.stacked()
        primary = self.ws / "main" / "repo"
        git("remote", "set-head", "origin", "-d", cwd=primary)
        git("remote", "set-url", "origin", str(self.ws / ".remotes" / "gone.git"), cwd=primary)
        run = self.epc("sync", ok=False)
        self.assertEqual(self.base(42), "main", run.stdout + run.stderr)
        self.assertNotIn("cannot read the default branch", run.stderr)
        self.assertIn("owner/repo#42 retargeted from feat/x to main", run.stdout)

    def test_epc_sync_retargets_through_two_merged_bases(self):
        self.stacked()
        run = self.epc("sync")
        self.assertEqual(self.base(42), "main")
        self.assertIn("owner/repo#42 retargeted from feat/x to main", run.stdout)

    def test_epc_sync_leaves_a_pr_whose_base_pr_is_open(self):
        self.stacked(base_state="open")
        self.epc("sync")
        self.assertEqual(self.base(42), "feat/x")
        self.assertNotIn(f"/repos/{REPO}/pulls/42", [path for path, _ in self.host.writes])

    def test_epc_sync_leaves_a_pr_whose_base_is_a_branch_name_reused_after_an_earlier_features_merged_pr(self):
        self.workspace("repo")
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Feature: #5", merged=True)
        self.feature_issue(number=17)
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y", body="- Feature: #18")
        self.epc("sync")
        self.assertEqual(self.base(42), "feat/x")

    def test_epc_sync_reads_a_merged_pr_whose_feature_line_names_a_gone_issue_as_one_without_the_line(self):
        self.workspace("repo")
        self.feature_issue(number=17)
        self.host.pull(REPO, 10, "alice", head="feat/w", body="- Feature: #99", merged=True)
        self.host.pull(REPO, 42, "alice", base="feat/w", head="feat/x", body="- Feature: #17")
        self.epc("sync")
        self.assertEqual(self.base(42), "feat/w")

    def test_epc_sync_closes_a_feature_issue_whose_prs_have_all_merged(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", merged=True)
        run = self.epc("sync")
        self.assertEqual((self.host.answers[ISSUE]["state"], self.host.answers[ISSUE]["state_reason"]),
                         ("closed", "completed"))
        self.assertIn("owner/repo#18 closed: its PRs merged", run.stdout)

    def test_epc_sync_keeps_a_feature_issue_open_while_one_of_its_prs_in_another_repo_is_open(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x", "--repo", "repo")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", merged=True)
        self.host.pull(LIB, 3, "alice", head="feat/x", body="- Feature: owner/repo#18")
        self.epc("sync")
        self.assertFalse(self.closed())

    def test_epc_sync_keeps_a_feature_issue_whose_only_pr_closed_unmerged(self):
        self.workspace("repo")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", state="closed")
        self.epc("sync")
        self.assertFalse(self.closed())

    def test_epc_sync_keeps_a_new_feature_issue_open_beside_an_earlier_features_merged_pr_on_the_same_branch_name(self):
        self.workspace("repo")
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Feature: #5", merged=True)
        self.feature_issue()
        self.epc("worktree", "add", "feat/x")
        self.epc("sync")
        self.assertFalse(self.closed())

    def test_epc_sync_keeps_a_feature_issue_with_an_unchecked_item_under_needs_attention(self):
        self.workspace("repo")
        self.feature_issue(body="## Needs attention\n\n- [x] Pick a name\n- [ ] Approve the design")
        self.epc("worktree", "add", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", merged=True)
        self.epc("sync")
        self.assertFalse(self.closed())

    def test_epc_sync_keeps_a_feature_issue_while_a_repo_holding_the_features_branch_has_no_merged_pr_of_it(self):
        self.workspace("repo", "lib")
        self.feature_issue()
        self.epc("worktree", "add", "feat/x", "--repo", "repo,lib")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", merged=True)
        self.epc("sync")
        self.assertFalse(self.closed())

    def test_epc_sync_closes_an_issue_whose_folder_was_already_removed_once_its_needs_attention_item_is_checked(self):
        self.workspace("repo")
        self.feature_issue(body="## Needs attention\n\n- [ ] Approve the design")
        self.epc("worktree", "add", "feat/x")
        self.commit(self.ws / "feat-x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat-x" / "repo")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat-x" / "repo")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", merged=True)
        run = self.epc("sync")
        self.assertFalse((self.ws / "feat-x").exists(), run.stdout)
        self.assertFalse(self.closed())
        self.host.answers[ISSUE]["body"] = "## Needs attention\n\n- [x] Approve the design"
        self.epc("sync")
        self.assertTrue(self.closed())

    def test_epc_sync_names_a_forks_retargeted_pr_by_its_number_kind_state_and_author_alone(self):
        self.stacked()
        self.host.permission(REPO, "bob", "read")
        self.host.pull(REPO, 43, "bob", base="feat/x", head="feat/y", head_repo="bob/repo")
        run = self.epc("sync")
        self.assertEqual(self.base(43), "main")
        self.assertIn("owner/repo#43 pr (fork) open bob retargeted\n", run.stdout)
        self.assertNotIn("#43 retargeted from", run.stdout)

    def test_epc_sync_leaves_the_base_of_a_pr_whose_head_is_the_branch_its_base_settles_on(self):
        self.stacked()
        self.host.pull(REPO, 43, "alice", base="feat/x", head="main")
        self.epc("sync")
        self.assertEqual(self.base(43), "feat/x")
        self.assertEqual(self.base(42), "main")

    def test_epc_sync_retargets_no_further_than_a_merged_base_whose_branch_has_an_open_pr(self):
        self.stacked()
        self.host.pull(REPO, 43, "alice", head="feat/w", body="- Feature: #16")
        self.epc("sync")
        self.assertEqual(self.base(42), "feat/w")

    def test_epc_sync_retargets_a_stacked_pr_past_a_merged_head_holding_an_untrusted_authors_open_pr(self):
        self.stacked()
        self.host.pull(REPO, 50, "mallory", head="feat/w")
        self.epc("sync")
        self.assertEqual(self.base(42), "main")

    def test_a_private_feature_issue_closes_once_its_public_repos_pr_merged(self):
        self.host.repo(REPO, private=True)
        self.workspace("repo", "lib")
        self.feature_issue()
        self.host.pull(LIB, 3, "alice", head="feat/x", body="## Needs attention\n\nNothing: ready to merge.", merged=True,
                       created="2026-01-03T00:00:00Z")
        run = self.epc("sync")
        self.assertTrue(self.closed(), run.stdout)

    def test_epc_sync_keeps_a_private_feature_issue_open_beside_a_public_repos_merged_pr_opened_before_it(self):
        self.host.repo(REPO, private=True)
        self.workspace("repo", "lib")
        self.feature_issue()
        self.host.pull(LIB, 3, "alice", head="feat/x", body="## Needs attention\n\nNothing: ready to merge.", merged=True,
                       created="2025-12-31T00:00:00Z")
        self.epc("sync")
        self.assertFalse(self.closed())

    def test_epc_sync_refuses_two_open_feature_issues_for_one_branch_and_closes_neither(self):
        self.host.repo(REPO, private=True)
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(number=19)
        self.host.pull(LIB, 3, "alice", head="feat/x", body="## Needs attention\n\nNothing: ready to merge.", merged=True,
                       created="2026-01-03T00:00:00Z")
        run = self.epc("sync", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stderr.count("are each titled for feat/x; close all but one"), 1, run.stderr)
        self.assertRegex(run.stderr, r"owner/repo#1[89] and owner/repo#1[89] are each titled for feat/x")
        self.assertFalse(self.closed())
        self.assertFalse(self.closed(f"/repos/{REPO}/issues/19"))


class StatusTest(HostCase):
    def epic(self, *features):
        """Epic #33 in Backlog, named by milestone 01 Kit, features its sub-issues, each in the
        milestone and in Backlog."""
        self.host.milestone(REPO, 1, "01 Kit", f"Epic: {REPO}#33")
        self.host.issue(REPO, 33, "alice", title="The epic", body="## Aim\n\nAn aim.", milestone="01 Kit")
        self.host.set_status(REPO, 33)
        for number, branch in features:
            self.host.issue(REPO, number, "alice", title=f"`{branch}`: a feature",
                            body="## Tasks\n\n- [ ] 1 First: Planned", milestone="01 Kit")
            self.host.set_status(REPO, number)
        self.host.sub_issues(REPO, 33, *((REPO, number) for number, _ in features))

    def test_a_feature_issue_turns_in_progress_at_its_first_task(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.set_status(REPO, 18)
        self.epc("worktree", "add", "feat/x")
        self.assertEqual(self.host.status_name(REPO, 18), "Backlog")
        self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertEqual(self.host.status_name(REPO, 18), "In progress")

    def test_a_feature_issue_in_review_stays_in_review_at_a_later_task(self):
        self.workspace("repo")
        self.feature_issue(body="## Tasks\n\n- [ ] 1 First: Planned\n- [ ] 2 Second: Planned")
        self.host.set_status(REPO, 18, "In review")
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "2", "feat/x")
        self.assertEqual(self.host.status_name(REPO, 18), "In review")

    def test_an_epic_turns_in_progress_at_its_first_features_first_task_and_its_backlog_features_turn_todo(self):
        self.workspace("repo")
        self.epic((18, "feat/x"), (19, "feat/y"), (20, "feat/z"))
        self.host.set_status(REPO, 20, "Done")
        self.epc("worktree", "add", "feat/x")
        self.epc("worktree", "add", "--task", "1", "feat/x")
        self.assertEqual([self.host.status_name(REPO, number) for number in (33, 18, 19, 20)],
                         ["In progress", "In progress", "Todo", "Done"])

    def test_epc_sync_turns_a_feature_issue_with_a_task_folder_in_progress(self):
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.set_status(REPO, 18)
        self.epc("sync")
        self.assertEqual(self.host.status_name(REPO, 18), "In progress")

    def test_epc_sync_leaves_the_status_of_a_feature_issue_without_a_task(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.set_status(REPO, 18)
        self.epc("worktree", "add", "feat/x")
        self.epc("sync")
        self.assertEqual(self.host.status_name(REPO, 18), "Backlog")

    def test_a_feature_issue_turns_done_once_its_prs_merged(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.set_status(REPO, 18, "In review")
        self.epc("worktree", "add", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18", merged=True)
        self.epc("sync")
        self.assertEqual(self.host.status_name(REPO, 18), "Done")

    def test_a_feature_issue_keeps_its_status_while_a_pr_of_it_is_open(self):
        self.workspace("repo")
        self.feature_issue()
        self.host.set_status(REPO, 18, "In review")
        self.epc("worktree", "add", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Feature: #18")
        self.epc("sync")
        self.assertEqual(self.host.status_name(REPO, 18), "In review")

    def test_a_refused_status_write_leaves_the_commands_output_and_result_unchanged(self):
        self.workspace("repo")
        self.feature_issue()
        self.feature_issue(number=19, branch="feat/y")
        self.host.set_status(REPO, 18)
        self.host.set_status(REPO, 19, refused=True)
        runs = []
        for branch in ("feat/x", "feat/y"):
            self.epc("worktree", "add", branch)
            run = self.epc("worktree", "add", "--task", "1", branch)
            runs.append((run.returncode, run.stdout.replace("feat-y", "feat-x").replace("feat/y", "feat/x")
                         .replace("#19", "#18"), run.stderr))
        self.assertEqual(runs[1], runs[0])
        self.assertEqual(self.host.status_name(REPO, 18), "In progress")
        self.assertIn((f"/repos/{REPO}/issues/19", {"status": "In progress"}), self.host.writes)
        self.assertEqual(self.host.status_name(REPO, 19), "Backlog")


if __name__ == "__main__":
    unittest.main()
