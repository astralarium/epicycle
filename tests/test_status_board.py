"""The PR status board: the provider seam and the README's board."""

import re
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from hoststub import HostStub  # noqa: E402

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
    def test_the_provider_seam_names_github_as_its_one_provider(self):
        self.assertEqual([p.name for p in provider.PROVIDERS], ["GitHub"])
        self.assertNotRegex((ROOT / "bin" / "epc").read_text(encoding="utf-8"), r"[\"']gh[\"']")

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

    def test_a_host_answer_cut_off_mid_read_raises_hosterror_naming_its_url(self):
        with HostStub() as host:
            host.cut()
            url = f"{host.url}/user"
            with self.assertRaisesRegex(provider.HostError, rf"^{re.escape(url)}: IncompleteRead\("):
                provider.Session(provider.GitHub(), "token").get(url)

    def test_a_refused_host_answer_cut_off_mid_read_raises_hosterror_keeping_its_status_with_an_empty_detail(self):
        with HostStub() as host:
            host.deny("/user", 403, "a refusal long enough to cut")
            host.cut()
            with self.assertRaises(provider.HostError) as raised:
                provider.Session(provider.GitHub(), "token").get(f"{host.url}/user")
        self.assertEqual((raised.exception.status, raised.exception.detail), (403, ""))

    def test_the_readmes_usage_gives_each_board_state_by_draft_and_assignment(self):
        board = section(flat(ROOT / "README.md"), "Usage")
        for state in ("Draft PR, unassigned: agents are working;", "Ready PR, your review requested: ready to merge;",
                      "PR or issue assigned to you: something needs attention."):
            self.assertIn(state, board)

    def test_the_readmes_usage_gives_an_unassigned_drafts_listed_questions_a_ready_prs_review_request_and_watching_each_repo_on_participating_and_mentions(
            self):
        board = section(flat(ROOT / "README.md"), "Usage")
        for text in ("Draft PR, unassigned: agents are working; its Needs attention lists the questions they hold, "
                     "each with the default they work on;",
                     "Ready PR, your review requested: ready to merge;",
                     "Watch each repo on Participating and @mentions: GitHub then notifies you of each assignment "
                     "and review request."):
            self.assertIn(text, board)

    def test_the_readmes_usage_has_the_user_name_an_epics_lead_give_each_further_orchestrator_its_own_app_and_move_a_feature_by_asking_the_agent_at_the_new_place_to_take_it_over(self):
        usage = section(flat(ROOT / "README.md"), "Usage")
        for text in ("Each other place running agents takes its own app:",
                     "A feature belongs to the place whose agent starts it. Where several places share an epic, tell "
                     "the agents at each place which one leads it: the lead plans it.",
                     "To move a feature, ask the agent at the new place to take it over; the agent at the first "
                     "place then stops."):
            self.assertIn(text, usage)

    def test_no_file_of_bin_lib_or_readme_names_action_needed(self):
        tracked = subprocess.run(["git", "ls-files", "-z", "bin", "lib", "README.md"], cwd=ROOT, capture_output=True,
                                 text=True, check=True).stdout.split("\0")
        for name in filter(None, tracked):
            self.assertNotIn("action-needed", (ROOT / name).read_text(encoding="utf-8", errors="replace"), name)

    def test_the_readmes_usage_has_the_user_approve_and_merge_each_pr_the_app_opened_and_merge_their_own_prs_through_the_merge_boxs_bypass_or_gh_pr_merge_merge(
            self):
        usage = section(flat(ROOT / "README.md"), "Usage")
        for text in ("approve and merge each PR your app opened.",
                     "Merge your own PRs through the merge box's bypass or `gh pr merge --merge`."):
            self.assertIn(text, usage)

    def test_the_readmes_usage_has_the_user_approve_a_stacked_pr_once_its_base_merged_and_the_pr_took_the_default_branch(
            self):
        self.assertIn("Approve a stacked PR once its base merged and the PR took the default branch.",
                      section(flat(ROOT / "README.md"), "Usage"))

    def test_the_readmes_usage_ends_in_the_paragraph_opening_under_the_repository_settings_epc_doctor_fix_applies_after_the_folder_structure_block_and_keeps_its_three_board_lines(
            self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        usage = text[text.index("## Usage\n"):text.index("\n## Commands\n")]
        paragraphs = usage.strip().split("\n\n")
        last = " ".join(paragraphs[-1].split())
        self.assertTrue(last.startswith("Under the repository settings `epc doctor --fix` applies,"), last)
        self.assertTrue(last.endswith("Merge your own PRs through the merge box's bypass or `gh pr merge --merge`."),
                        last)
        self.assertTrue(paragraphs[-2].startswith("```\n<workspace>/") and paragraphs[-2].endswith("```"),
                        paragraphs[-2])
        self.assertEqual(paragraphs[-3], "Workspace folder structure:")
        board = [line for line in usage.splitlines()
                 if line.startswith(("- Draft PR, unassigned:", "- Ready PR", "- PR or issue assigned to you:"))]
        self.assertEqual(len(board), 3, board)


if __name__ == "__main__":
    unittest.main()
