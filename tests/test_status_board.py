"""The PR status board: the deliver skill's rules, the provider seam and the README's searches."""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import provider  # noqa: E402


def flat(path):
    """The file's text with each whitespace run as one space."""
    return " ".join(path.read_text(encoding="utf-8").split())


def section(text, heading):
    """The text of the `## ` section whose heading starts with heading."""
    start = text.index(f"## {heading}")
    end = text.find(" ## ", start + 3)
    return text[start:end if end != -1 else len(text)]


class StatusBoardTest(unittest.TestCase):
    def setUp(self):
        self.text = flat(DELIVER)

    def test_the_skill_marks_a_pr_ready_only_when_check_merge_passes_its_reviews_are_settled_its_body_is_final_and_no_item_of_the_users_is_due_before_the_merge(self):
        self.assertIn("Mark it ready (`gh pr ready`) only when `check.merge` passes, its reviews are settled, "
                      "its body is final and no item of the user's is due before the merge", section(self.text, "7."))
        self.assertIn("An item due before the merge keeps the PR a labelled draft", self.text)

    def test_the_skill_removes_the_action_needed_label_before_it_marks_a_pr_ready(self):
        self.assertIn("before the merge; remove the label first.", section(self.text, "7."))
        self.assertIn("a ready PR means merge now and never carries the label", self.text)

    def test_the_label_is_created_through_the_provider_seam_which_names_github_as_its_one_provider(self):
        self.assertEqual([p.name for p in provider.PROVIDERS], ["GitHub"])
        self.assertEqual(provider.GitHub().label_command("owner/repo")[:7],
                         ["gh", "label", "create", "action-needed", "--force", "--repo", "owner/repo"])
        epc = (ROOT / "bin" / "epc").read_text(encoding="utf-8")
        self.assertIn("provider.create_label(root)", epc)
        self.assertNotRegex(epc, r"[\"']gh[\"']")

    def test_the_provider_names_the_owner_and_repo_of_github_origins_alone(self):
        github = provider.GitHub()
        for url in ("https://github.com/owner/repo.git", "https://github.com/owner/repo", "git@github.com:owner/repo.git",
                    "ssh://git@github.com/owner/repo.git", "https://user@github.com/owner/repo.git",
                    "ssh://github.com/owner/repo.git", "github.com:owner/repo.git"):
            self.assertEqual(github.repo(url), "owner/repo", url)
        for url in ("https://gitlab.com/owner/repo.git", "https://github.com.example.invalid/owner/repo.git",
                    "/srv/repo.git", "https://github.com/owner", ""):
            self.assertIsNone(github.repo(url), url)
        self.assertEqual(provider.provider("https://gitlab.com/owner/repo.git"), (None, None))

    def test_a_gh_running_past_the_timeout_is_named_with_the_command_to_run(self):
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            scratch = Path(scratch)
            (scratch / "bin").mkdir()
            gh = scratch / "bin" / "gh"
            gh.write_text("#!/bin/sh\nexec sleep 5\n")
            gh.chmod(0o755)
            # A hook's GIT_DIR and the like name the kit's repository; the scratch repo takes none.
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(PATH=f"{scratch / 'bin'}{os.pathsep}{os.environ['PATH']}", GIT_CONFIG_GLOBAL=str(GITCONFIG),
                       GIT_CONFIG_NOSYSTEM="1")
            subprocess.run(["git", "init", "-q", scratch / "repo"], env=env, check=True)
            subprocess.run(["git", "-C", scratch / "repo", "remote", "add", "origin", "git@github.com:owner/repo.git"],
                           env=env, check=True)
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(provider, "TIMEOUT", 0.2):
                line = provider.create_label(scratch / "repo")
        self.assertIn("create the label action-needed on GitHub: gh ran past 0.2s; run gh label create", line)
        self.assertIn("--repo owner/repo", line)

    def test_the_skill_adds_the_action_needed_label_with_each_user_check_decision_and_blocked_task_and_removes_it_once_the_user_answers(self):
        work = section(self.text, "6.")
        self.assertIn("(a user check, a decision, a blocked task), add the label to the draft PR "
                      "(`gh pr edit <n> --add-label action-needed`)", work)
        self.assertIn("remove the label once the user answers (`gh pr edit <n> --remove-label action-needed`)", work)
        self.assertIn("set the task to Blocked by its open-question issue (a change: an open item in its PR) "
                      "and label the PR (§6)", self.text)

    def test_the_skill_opens_a_labelled_issue_for_an_item_due_after_the_merge(self):
        self.assertIn("An item due after the merge (publishing, a release, a repository setting) gets an issue "
                      "(`gh issue create --label action-needed`), named in the PR body.", section(self.text, "6."))

    def test_a_change_and_an_epic_each_open_their_draft_pr_at_their_first_push(self):
        self.assertIn("A change opens its draft PR at its first push (`gh pr create --draft --base <base branch>`)",
                      self.text)
        self.assertIn("open the epic's draft PR at the epic branch's first push holding a commit, step 2's or else "
                      "the first task's landing (`gh pr create --draft --base <base branch> --milestone \"<epic>\"`)",
                      section(self.text, "2."))
        self.assertIn("Finish the body of the draft PR opened at the first push (a change: §3; an epic: §2)",
                      section(self.text, "7."))
        self.assertNotIn("gh pr create", section(self.text, "7."))

    def test_the_skill_opens_a_pr_body_with_what_is_needed_from_the_user_or_with_nothing_needed(self):
        self.assertIn("Its body opens with \"What's needed from you\", the user's items, or \"Nothing: ready to merge\"; "
                      "then: - what it delivers", section(self.text, "7."))

    def test_the_skills_resuming_reads_the_labelled_prs_and_issues_before_the_worktrees(self):
        resuming = section(self.text, "Resuming")
        labelled = resuming.index("`gh search issues --label action-needed --include-prs --state open --repo <owner>/<repo> …`")
        self.assertLess(labelled, resuming.index("(`git worktree list`)"))
        self.assertIn("At the start of each session and when the user says so", resuming)
        self.assertIn("what merged, was commented, closed or labelled", resuming)

    def test_the_skill_names_a_milestone_per_epic_and_an_issue_per_feature_with_a_task_list(self):
        plan = section(self.text, "2.")
        self.assertIn("**Milestone**: one per epic, the same title in each repo the epic changes, its description "
                      "linking the design doc (`gh api repos/{owner}/{repo}/milestones", plan)
        self.assertIn("**Feature issue**: one per feature", plan)
        self.assertIn("then `## Tasks`, a task list of `- [ ] <n> <title>: <status>`, the status Planned, "
                      "In progress (`<branch>`), Review <n> or Blocked by #<m>; a done task is checked and ends in its commit.", plan)
        self.assertIn("No issue per task, no sub-issues, no project boards.", plan)

    def test_the_skills_design_doc_holds_no_status_section(self):
        plan = section(self.text, "2.")
        sections = re.findall(r"- \*\*([^*]+)\*\*:", plan[:plan.index("2. Commit the design doc")])
        self.assertEqual(sections, ["Scope", "Features", "Tasks", "Milestones", "Binding decisions"])
        self.assertIn("Statuses, the user's items and open questions live on the provider", plan)
        self.assertNotRegex(self.text, r"\*\*(Status|User checks|Open items|Rulings)\*\*")

    def test_the_skill_rewrites_the_feature_issues_task_line_at_each_task_status_change(self):
        self.assertIn("Rewrite the task's line at each status change (`gh issue view <n> --json body`, then "
                      "`gh issue edit <n> --body-file -`).", section(self.text, "2."))
        loop = section(self.text, "3.")
        self.assertIn("Set its line on the feature issue to In progress (`<branch>`) before cutting the task branch", loop)
        self.assertIn("At each round, here and in step 5, set the task's line to Review <n>.", loop)
        self.assertIn("check the task's line on the feature issue, ending it in the merge commit", loop)

    def test_the_skill_opens_each_feature_pr_with_a_closing_keyword_for_its_feature_issue(self):
        plan = section(self.text, "2.")
        self.assertIn("Its body says `Closes #<feature issue>`; task commits carry no closing keyword.", plan)
        self.assertIn("each PR says `Part of <owner>/<lead>#<n>`, the last to merge `Closes <owner>/<lead>#<n>`", plan)
        self.assertIn("close a feature issue the merge left open (`gh issue close <n>`)", section(self.text, "7."))

    def test_the_skill_links_a_design_doc_in_another_repo_by_commit_permalink(self):
        self.assertIn("A design doc in another repo is linked by commit permalink "
                      "(`https://github.com/<owner>/<repo>/blob/<commit>/<path>`).", section(self.text, "2."))

    def test_the_skills_resuming_reads_the_milestones_issues_and_prs_before_the_worktrees(self):
        resuming = section(self.text, "Resuming")
        worktrees = resuming.index("(`git worktree list`)")
        for command in ("`gh issue list --milestone \"<epic>\" --state all`",
                        "`gh pr list --state all --search 'milestone:\"<epic>\"'`"):
            self.assertLess(resuming.index(command), worktrees)
        self.assertIn("per-repo lists are the source of truth, search lags writes; a merged PR runs §7 step 4", resuming)

    def test_the_readme_names_the_two_saved_searches_to_watch(self):
        readme = flat(ROOT / "README.md")
        for search in ("`is:pr is:open draft:false`", "`is:open label:action-needed`"):
            self.assertIn(search, readme)
        self.assertTrue(re.search(r"`epc install` creates the label", readme))


if __name__ == "__main__":
    unittest.main()
